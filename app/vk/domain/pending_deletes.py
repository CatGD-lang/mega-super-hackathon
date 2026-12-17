"""Best-effort removal of confirmed, explicitly temporary VK conversation notices."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

from app.db.vk_storage.operations import (
    Operation,
    OperationClaim,
    OperationDispatch,
    OperationStatus,
    SQLiteOperations,
)
from app.db.vk_storage.scoped import ChatRef, ScopeError
from app.vk.transport.capabilities import probe_chat_capabilities
from app.vk.transport.errors import VkAuthError, VkError, VkFatalApiError, VkTransientError
from app.vk.transport.events import CHAT_BASE

from .delivery import Client

PENDING_DELETE_PREFIX = "vk-pending-delete-v1:"
DELETE_GRACE_SECONDS = 300
_DELETE = "messages.delete"


def _id(value: object, *, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value < 2**63


def _eq(value: object, expected: int) -> bool:
    return type(value) is int and value == expected


def _single(payload: object) -> dict | None:
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
        return payload[0]
    return None


def _sent_ids(payload: object, peer: int) -> tuple[int, int] | None:
    row = _single(payload)
    if row is None or "error" in row or not _eq(row.get("peer_id"), peer):
        return None
    cmid, global_id = row.get("conversation_message_id"), row.get("message_id")
    # VK may return zero for the global ID in a conversation. It is not a CMID.
    if _id(cmid) and _id(global_id, minimum=0):
        return cmid, global_id
    return None


def _confirmed_delete(payload: object, peer: int, cmid: int) -> bool:
    row = _single(payload)
    return (row is not None and "error" not in row and _eq(row.get("response"), 1)
            and _eq(row.get("conversation_message_id"), cmid)
            and ("peer_id" not in row or _eq(row["peer_id"], peer)))


@dataclass(frozen=True, slots=True)
class _Notice:
    chat: ChatRef
    org_id: int
    pending_id: int
    cmid: int
    global_id: int

    @property
    def key(self) -> str:
        return (f"{PENDING_DELETE_PREFIX}{self.chat.chat_id}:{self.org_id}:"
                f"{self.pending_id}:{self.cmid}:{self.global_id}")

    @property
    def params(self) -> dict:
        return {"peer_id": self.chat.native_peer_id, "cmids": [self.cmid], "delete_for_all": 1}

    @classmethod
    def recover(cls, op: Operation) -> _Notice | None:
        if not PendingDeletes.owns(op) or op.max_attempts != 1:
            return None
        try:
            chat_id, org_id, pending_id, cmid, global_id = map(
                int, op.operation_key.removeprefix(PENDING_DELETE_PREFIX).split(":"),
            )
            chat = ChatRef("vk", chat_id, op.group_id, op.peer_id, "conversation")
        except ValueError:
            return None
        if (op.peer_id <= CHAT_BASE or not all(map(_id, (org_id, pending_id, cmid)))
                or not _id(global_id, minimum=0)):
            return None
        notice = cls(chat, org_id, pending_id, cmid, global_id)
        return notice if notice.key == op.operation_key else None

    def pending_scope(self, op: Operation) -> tuple:
        return self.pending_id, op.group_id, self.chat.chat_id, self.cmid, op.not_before


_PENDING = (
    "platform = 'vk' AND id = ? AND bot_id = ? AND chat_id = ? AND message_id = ? AND delete_at = ?"
)


def _forget(conn: sqlite3.Connection, notice: _Notice, op: Operation) -> None:
    conn.execute(f"DELETE FROM pending_deletes WHERE {_PENDING}", notice.pending_scope(op))


def update_pending_delete(conn: sqlite3.Connection, op: Operation) -> None:
    """Compose with the shared journal's on_terminal hook (including its reaper)."""
    if op.status not in (
        OperationStatus.SUCCEEDED, OperationStatus.FAILED, OperationStatus.UNKNOWN,
    ):
        return
    notice = _Notice.recover(op)
    if notice is not None:
        _forget(conn, notice, op)


def _current_chat(conn: sqlite3.Connection, chat: ChatRef, org_id: int) -> bool:
    return conn.execute(
        """SELECT 1 FROM chats c JOIN portal_orgs o ON o.id = c.org_id
           WHERE c.platform = 'vk' AND c.bot_id = ? AND c.chat_id = ? AND c.native_peer_id = ?
           AND c.peer_kind = 'conversation' AND c.org_id = ? AND c.enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id, org_id),
    ).fetchone() is not None


def _live_notice(payload: object, notice: _Notice) -> bool:
    if not isinstance(payload, dict) or not _eq(payload.get("count"), 1):
        return False
    row = _single(payload.get("items"))
    return (row is not None and "action" not in row and "error" not in row
            and _eq(row.get("peer_id"), notice.chat.native_peer_id)
            and _eq(row.get("conversation_message_id"), notice.cmid)
            and _eq(row.get("from_id"), -notice.chat.bot_id)
            and (notice.global_id == 0 or _eq(row.get("id"), notice.global_id)))


class PendingDeletes:
    """Run through the existing messages.delete consumer, not a second method claimer.

    The journal's terminal callback must include update_pending_delete. Only this
    component writes paired intents; bare pending rows have no verified provenance.
    """

    def __init__(
        self, operations: SQLiteOperations, client: Client, *, bot_id: int,
        peers: frozenset[int], can_delete: Callable[[ChatRef, int], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not _id(bot_id) or any(not _id(peer, minimum=CHAT_BASE + 1) for peer in peers):
            raise ScopeError("Invalid VK notice delete scope")
        self._operations = operations
        self._client = client
        self._bot_id = bot_id
        self._peers = frozenset(peers)
        self._can_delete = can_delete
        self._clock = clock

    @staticmethod
    def owns(op: Operation) -> bool:
        """Namespace routing only; dispatch_claim still validates the full scope."""
        return op.method == _DELETE and op.operation_key.startswith(PENDING_DELETE_PREFIX)

    def _allowed(self, chat: ChatRef, org_id: int) -> bool:
        return (chat.platform == "vk" and chat.bot_id == self._bot_id
                and chat.peer_kind == "conversation" and chat.native_peer_id in self._peers
                and self._can_delete(chat, org_id) is True)

    async def finish_sent(
        self, dispatch: OperationDispatch, result: object, *, chat: ChatRef,
        org_id: int | None, ttl_seconds: int,
    ) -> bool:
        """Fence send completion and schedule deletion together, or schedule nothing.

        Call only for a server-selected temporary in-chat notice, using the exact
        result of this dispatch and the *pre-send* chat/org snapshot. Never use
        this for log destinations, DM, input messages, or a guessed CMID.
        True means the send outcome was committed, not that cleanup was queued.
        """
        op = dispatch.claim.operation
        if (op.group_id != self._bot_id or op.method != "messages.send"
                or op.status is not OperationStatus.RUNNING or chat.platform != "vk"
                or chat.bot_id != self._bot_id or chat.peer_kind != "conversation"
                or chat.native_peer_id != op.peer_id):
            raise ScopeError("Invalid VK temporary notice send scope")
        if type(ttl_seconds) is not int or not 0 <= ttl_seconds < 2**31:
            raise ValueError("Invalid VK temporary notice TTL")
        params = dispatch.params
        peers = params.get("peer_ids")
        if (not isinstance(peers, list) or len(peers) != 1 or not _eq(peers[0], op.peer_id)
                or "peer_id" in params):
            raise ScopeError("Temporary notice requires singleton VK peer_ids send")
        ids = _sent_ids(result, op.peer_id)
        outcome = OperationStatus.SUCCEEDED if ids is not None else OperationStatus.UNKNOWN

        def finish(conn: sqlite3.Connection, now: float) -> bool:
            if not SQLiteOperations.finish_in_transaction(conn, now, dispatch.claim,
                                                          outcome=outcome):
                return False
            if (ids is None or not ttl_seconds or not _id(org_id) or not self._allowed(chat, org_id)
                    or not _current_chat(conn, chat, org_id)):
                return True
            cmid, global_id = ids
            # Round up: an integer SQLite timestamp must not shorten the visible TTL.
            delete_at = math.ceil(now + ttl_seconds)
            row = conn.execute(
                """INSERT INTO pending_deletes(platform, bot_id, chat_id, message_id,
                                               delete_at, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?)
                   ON CONFLICT(platform, bot_id, chat_id, message_id) WHERE platform = 'vk'
                   DO NOTHING RETURNING id""",
                (self._bot_id, chat.chat_id, cmid, delete_at, int(now)),
            ).fetchone()
            if row is not None:
                notice = _Notice(chat, org_id, row[0], cmid, global_id)
                SQLiteOperations.put_in_transaction(
                    conn, now, self._bot_id, notice.key, peer_id=op.peer_id, method=_DELETE,
                    params=notice.params, not_before=delete_at,
                    deadline=delete_at + DELETE_GRACE_SECONDS, max_attempts=1,
                )
            return True

        return await self._operations._run(finish)

    def _scope(self, conn: sqlite3.Connection, notice: _Notice, op: Operation) -> bool:
        return (self._allowed(notice.chat, notice.org_id)
                and _current_chat(conn, notice.chat, notice.org_id)
                and conn.execute(f"SELECT 1 FROM pending_deletes WHERE {_PENDING}",
                                 notice.pending_scope(op)).fetchone() is not None)

    async def dispatch_claim(
        self, claim: OperationClaim, *, stopping: Callable[[], bool] | None = None,
    ) -> OperationStatus | None:
        """Handle one fenced reservation. Never requeue a potentially sent delete."""
        op = claim.operation
        if (not self.owns(op) or op.group_id != self._bot_id
                or op.status is not OperationStatus.CLAIMED):
            return None
        notice = _Notice.recover(op)
        if notice is None:
            return OperationStatus.FAILED if await self._operations.reject_claim(claim) else None

        def scope(conn: sqlite3.Connection, now: float) -> bool:
            return op.not_before <= now < op.deadline and self._scope(conn, notice, op)

        if stopping is not None and stopping():
            await self._operations.release_claim(claim)
            return None

        def preflight(conn: sqlite3.Connection, now: float) -> bool:
            return (conn.execute(
                """SELECT 1 FROM vk_operations WHERE group_id = ? AND peer_id = ?
                   AND operation_key = ? AND method = 'messages.delete' AND status = 'claimed'
                   AND claim_token = ? AND claim_expires_at > ?""",
                (op.group_id, op.peer_id, op.operation_key, claim.token, now),
            ).fetchone() is not None and scope(conn, now))

        if not await self._operations._run(preflight, write=False):
            return (OperationStatus.FAILED if await self._operations.reject_claim(claim) else None)

        try:
            payload = await self._client.call("messages.getByConversationMessageId", {
                "peer_id": op.peer_id, "conversation_message_ids": [notice.cmid],
            })
        except VkAuthError:
            await self._operations.release_claim(claim)
            raise
        except VkTransientError:
            # Leave the unstarted reservation for lease expiry; retry only the read,
            # within the original deadline, without a hot release/claim loop.
            return OperationStatus.CLAIMED
        except VkError:
            payload = None
        verified = _live_notice(payload, notice)
        if verified and not (stopping is not None and stopping()):
            roles = await probe_chat_capabilities(self._client, self._bot_id, op.peer_id)
            verified = roles.admin_observed is True
        if stopping is not None and stopping():
            await self._operations.release_claim(claim)
            return None
        if not verified:
            return (OperationStatus.FAILED if await self._operations.reject_claim(claim) else None)

        request = await self._operations.begin_dispatch(claim, authorize=scope)
        if request is None:
            return None
        wire = request.params
        remaining = min(request.claim.expires_at, op.deadline) - self._clock()
        outcome = OperationStatus.FAILED
        auth_error = None
        if (remaining > 0 and not (stopping is not None and stopping())
                and json.dumps(wire, sort_keys=True) == json.dumps(notice.params, sort_keys=True)):
            try:
                async with asyncio.timeout(remaining):
                    response = await self._client.call(_DELETE, wire)
                outcome = (OperationStatus.SUCCEEDED if _confirmed_delete(
                    response, op.peer_id, notice.cmid,
                ) else OperationStatus.UNKNOWN)
            except VkAuthError as error:
                auth_error = error
            except VkFatalApiError:
                pass  # Explicit API rejection (not an ambiguous HTTP/transport failure).
            except (TimeoutError, VkError):
                outcome = OperationStatus.UNKNOWN
            # External cancellation/crash intentionally leaves running for the reaper.

        def finish(conn: sqlite3.Connection, now: float) -> OperationStatus:
            resolved = outcome if self._scope(conn, notice, op) else OperationStatus.UNKNOWN
            if not SQLiteOperations.finish_in_transaction(conn, now, request.claim,
                                                          outcome=resolved):
                return OperationStatus.UNKNOWN
            _forget(conn, notice, op)
            return resolved

        completed = await self._operations._run(finish)
        if auth_error is not None:
            raise auth_error
        return completed
