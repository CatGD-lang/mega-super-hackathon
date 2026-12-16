"""Capability-gated sanctions over the shared, fenced VK operation journal."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

import aiosqlite

from app.db.contract.models import Chat
from app.db.vk_storage.operations import OperationClaim, OperationStatus, SQLiteOperations
from app.db.vk_storage.operations import operation_key as make_key
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopedStore, ScopeError, UserRef
from app.vk.transport.errors import (
    VkApiError,
    VkBatchError,
    VkError,
    VkFatalError,
    VkTransientError,
    VkUnknownOutcome,
)
from app.vk.transport.events import CHAT_BASE

from .membership import Directory, Guard, MethodClient, is_human

_DELETE = "messages.delete"
_KICK = "messages.removeChatUser"
_BACKOFF = {6: 2, 9: 16, 29: 61, 984: 16}
_DENIED = frozenset({5, 7, 14, 15, 27, 917, 924, 925, 936, 945, 946, 983, 1017})
_NOT_FOUND = frozenset({927, 935})


class EffectStatus(StrEnum):
    QUEUED = "queued"
    APPLIED = "applied"
    UNSUPPORTED = "unsupported"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    RETRYABLE = "retryable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class EffectCapabilities:
    """Explicit pilot grants for exactly one chat; observations do not grant them."""

    delete_for_all: bool = False
    kick: bool = False
    full_message_stream: bool = False


@dataclass(frozen=True, slots=True)
class SanctionIntent:
    """Trusted, replayable source context; do not reconstruct it from callback JSON."""

    source_id: str = field(repr=False)
    chat: ChatRef
    org_id: int
    target: UserRef
    actor: UserRef | None = None
    message: MessageRef | None = None  # None selects kick, not ban
    automatic_mode: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source_id, str) or not 1 <= len(self.source_id) <= 256
            or not self.source_id.isprintable()
            or self.chat.platform != "vk" or self.chat.peer_kind != "conversation"
            or self.chat.native_peer_id is None or self.chat.native_peer_id <= CHAT_BASE
            or type(self.org_id) is not int or self.org_id <= 0
            or self.target.platform != "vk" or not is_human(self.target.user_id)
            or self.actor is not None and (
                self.actor.platform != "vk" or not is_human(self.actor.user_id)
            )
            or self.message is not None and self.message.chat != self.chat
            or self.actor is None and (
                self.message is None or self.automatic_mode not in {"auto", "review"}
            )
            or self.actor is not None and self.automatic_mode is not None
        ):
            raise ScopeError("Invalid VK sanction scope")

    @property
    def method(self) -> str:
        return _DELETE if self.message is not None else _KICK

    @property
    def key(self) -> str:
        actor = self.actor.user_id if self.actor else "auto"
        cmid = self.message.message_id if self.message else "member"
        return make_key(
            "vk-sanction", self.source_id, self.method,
            f"{self.chat.bot_id}:{self.chat.native_peer_id}:{self.chat.chat_id}:{self.org_id}:"
            f"{actor}:{self.target.user_id}:{cmid}",
        )

    @property
    def params(self) -> dict:
        peer = self.chat.native_peer_id
        if self.message is not None:
            return {"peer_id": peer, "cmids": [self.message.message_id], "delete_for_all": 1}
        return {"chat_id": peer - CHAT_BASE, "member_id": self.target.user_id}


@dataclass(frozen=True, slots=True)
class EffectResult:
    status: EffectStatus
    intent: SanctionIntent | None = field(default=None, repr=False)
    effect: Literal["native"] = "native"


class SanctionExecutor:
    """Enqueue scoped requests and dispatch only an exactly matching external claim.

    SQLiteOperations.claim is group-wide, so the owner of the queue must route the
    claim and recover the original trusted intent context. This class NEVER claims
    the next row itself and never begins/releases a different worker's method.
    """

    def __init__(
        self, client: MethodClient, store: ScopedStore, operations: SQLiteOperations, *,
        directory: Directory | None = None,
        capabilities: Callable[[ChatRef], EffectCapabilities] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._store = store
        self._operations = operations
        self._directory = directory or Directory(client, store, clock=clock)
        self._capabilities = capabilities
        self._clock = clock

    def _enabled(self, chat: ChatRef, *, deletes: bool, automatic: bool) -> bool:
        if self._capabilities is None:
            return False
        caps = self._capabilities(chat)
        return (caps.delete_for_all if deletes else caps.kick) is True and (
            not automatic or caps.full_message_stream is True
        )

    async def enqueue_delete(
        self, message: MessageRef, target: UserRef, *, source_id: str, actor: UserRef | None = None,
        expected_org_id: int | None = None, expected_mode: str | None = None,
    ) -> EffectResult:
        return await self._enqueue(
            message.chat, target, source_id, actor, message, expected_org_id, expected_mode,
        )

    async def enqueue_kick(
        self, chat: ChatRef, target: UserRef, *, source_id: str, actor: UserRef,
        expected_org_id: int | None = None,
    ) -> EffectResult:
        if actor is None:
            return EffectResult(EffectStatus.DENIED)
        return await self._enqueue(chat, target, source_id, actor, None, expected_org_id, None)

    async def _enqueue(
        self, chat: ChatRef, target: UserRef, source_id: str, actor: UserRef | None,
        message: MessageRef | None, expected_org_id: int | None, expected_mode: str | None,
    ) -> EffectResult:
        try:
            current = await self._store.get_chat(chat)
            if (
                current is None or not current.enabled or not current.org_id
                or expected_org_id is not None and current.org_id != expected_org_id
                or expected_mode is not None and current.mode != expected_mode
            ):
                return EffectResult(EffectStatus.DENIED)
            mode = current.mode if actor is None else None
            if mode not in {None, "auto", "review"}:
                return EffectResult(EffectStatus.DENIED)
            intent = SanctionIntent(source_id, chat, current.org_id, target, actor, message, mode)
        except ScopeError:
            return EffectResult(EffectStatus.DENIED)
        except aiosqlite.Error:
            return EffectResult(EffectStatus.RETRYABLE)
        if not self._enabled(chat, deletes=message is not None, automatic=actor is None):
            return EffectResult(EffectStatus.UNSUPPORTED)
        operation = await self._operations.put(
            self._store.bot_id, intent.key, peer_id=chat.native_peer_id, method=intent.method,
            params=intent.params, deadline=self._clock() + 120,
        )
        status = {
            OperationStatus.SUCCEEDED: EffectStatus.APPLIED,
            OperationStatus.FAILED: EffectStatus.DENIED,
            OperationStatus.UNKNOWN: EffectStatus.UNKNOWN,
            OperationStatus.RUNNING: EffectStatus.UNKNOWN,
        }.get(operation.status, EffectStatus.QUEUED)
        return EffectResult(status, intent)

    async def _guard(self, intent: SanctionIntent) -> EffectStatus | None:
        try:
            current = await self._store.get_chat(intent.chat)
        except ScopeError:
            return EffectStatus.DENIED
        if not _current_scope(current, intent):
            return EffectStatus.DENIED
        if intent.message is None and intent.actor is None:
            return EffectStatus.UNSUPPORTED
        if not self._enabled(
            intent.chat, deletes=intent.message is not None, automatic=intent.actor is None,
        ):
            return EffectStatus.UNSUPPORTED
        if intent.message is not None:
            # A normalized reply or a command parameter cannot attest the stored author.
            try:
                payload = await self._client.call("messages.getByConversationMessageId", {
                    "peer_id": intent.chat.native_peer_id,
                    "conversation_message_ids": [intent.message.message_id],
                })
            except VkTransientError:
                return EffectStatus.RETRYABLE
            except VkError:
                return EffectStatus.DENIED
            if not _verified_message(payload, intent):
                return EffectStatus.DENIED
        guard = await self._directory.guard_target(
            intent.chat, intent.target, actor=intent.actor, kick=intent.message is None,
        )
        if guard is not Guard.ALLOWED:
            return EffectStatus(guard.value)
        current = await self._store.get_chat(intent.chat)
        if (
            not _current_scope(current, intent)
            or not self._enabled(intent.chat, deletes=intent.message is not None,
                                 automatic=intent.actor is None)
        ):
            return EffectStatus.DENIED
        return None

    async def dispatch_claim(self, claim: OperationClaim, intent: SanctionIntent) -> EffectResult:
        op = claim.operation
        if (
            op.status is not OperationStatus.CLAIMED or op.method != intent.method
            or op.operation_key != intent.key or op.peer_id != intent.chat.native_peer_id
            or op.group_id != self._store.bot_id or op.group_id != intent.chat.bot_id
        ):
            return EffectResult(EffectStatus.DENIED)
        try:
            decision = await self._guard(intent)
        except aiosqlite.Error:
            decision = EffectStatus.RETRYABLE
        except ScopeError:
            decision = EffectStatus.DENIED
        request = await self._operations.begin_dispatch(claim)
        if request is None:
            return EffectResult(EffectStatus.UNKNOWN, intent)
        wire = request.params
        if (
            request.claim.operation.method != intent.method
            or json.dumps(wire, sort_keys=True) != json.dumps(intent.params, sort_keys=True)
        ):
            decision = EffectStatus.DENIED
        retry_code = None
        if decision is None:
            try:
                response = await self._client.call(op.method, wire)
                decision = _response_status(response, intent)
            except VkError as error:
                retry_code = _api_code(error, intent)
                decision = _error_status(error, retry_code)
            # Cancellation or an unexpected exception leaves running work for the
            # journal to reap as unknown; never release it back to the ready queue.
        if decision is EffectStatus.RETRYABLE:
            delayed = await self._operations.retry_not_accepted(
                request.claim, delay_seconds=_BACKOFF.get(retry_code, 2) + random.random(),
            )
            current = await self._operations.get(op.group_id, op.operation_key) if delayed else None
            if current is None:
                decision = EffectStatus.UNKNOWN
            elif current.status is OperationStatus.FAILED:
                decision = EffectStatus.DENIED
        else:
            outcome = {
                EffectStatus.APPLIED: OperationStatus.SUCCEEDED,
                EffectStatus.UNKNOWN: OperationStatus.UNKNOWN,
            }.get(decision, OperationStatus.FAILED)
            if not await self._operations.finish(request.claim, outcome=outcome):
                decision = EffectStatus.UNKNOWN
        return EffectResult(decision, intent)


def _current_scope(current: Chat | None, intent: SanctionIntent) -> bool:
    return (
        current is not None and current.enabled and current.org_id == intent.org_id
        and (intent.automatic_mode is None or current.mode == intent.automatic_mode)
    )


def _verified_message(payload: object, intent: SanctionIntent) -> bool:
    if not isinstance(payload, dict) or not _exact_int(payload.get("count"), 1):
        return False
    rows = payload.get("items")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    row = rows[0]
    return (
        intent.message is not None and "action" not in row
        and _exact_int(row.get("peer_id"), intent.chat.native_peer_id)
        and _exact_int(row.get("conversation_message_id"), intent.message.message_id)
        and _exact_int(row.get("from_id"), intent.target.user_id)
    )


def _exact_int(value: object, expected: int | None) -> bool:
    return type(value) is int and value == expected


def _response_status(payload: object, intent: SanctionIntent) -> EffectStatus:
    if intent.message is None:
        return EffectStatus.APPLIED if _exact_int(payload, 1) else EffectStatus.UNKNOWN
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        return EffectStatus.UNKNOWN
    row = payload[0]
    if (
        not _exact_int(row.get("conversation_message_id"), intent.message.message_id)
        or "peer_id" in row and not _exact_int(row["peer_id"], intent.chat.native_peer_id)
    ):
        return EffectStatus.UNKNOWN
    if "error" not in row and _exact_int(row.get("response"), 1):
        return EffectStatus.APPLIED
    return EffectStatus.UNKNOWN


def _api_code(error: VkError, intent: SanctionIntent | None = None) -> int | None:
    if isinstance(error, VkApiError):
        return error.code
    if isinstance(error, VkBatchError) and intent and intent.message and len(error.items) == 1:
        item = error.items[0]
        if item.target_id == intent.message.message_id and item.outcome == "rejected":
            return item.code
    return None


def _error_status(error: VkError, code: int | None) -> EffectStatus:
    if isinstance(error, VkUnknownOutcome):
        return EffectStatus.UNKNOWN
    if code in _BACKOFF:
        return EffectStatus.RETRYABLE
    if code in _NOT_FOUND:
        return EffectStatus.NOT_FOUND
    if code in _DENIED or isinstance(error, VkFatalError):
        return EffectStatus.DENIED
    return EffectStatus.UNKNOWN
