"""Durable command replies and a separate neutral button acknowledgement."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.operations import Operation, OperationStatus, SQLiteOperations, operation_key
from app.db.vk_storage.review import REVIEW_REPLY_TTL
from app.db.vk_storage.scoped import ChatRef
from app.vk.transport.client import VkParam
from app.vk.transport.errors import VkAuthError, VkError
from app.vk.transport.events import (
    CHAT_BASE,
    ButtonPress,
    DirectMessagePermission,
    IncomingEdit,
    IncomingMessage,
    OutgoingMessage,
)

_MAX_MESSAGE_UNITS = 4096
_MAX_PARTS = 16
REPLY_TTL = REVIEW_REPLY_TTL
SCOPED_REPLY_PREFIX = "vk-scoped-reply:"
LINK_REPLY_PREFIX = "vk-link-reply:"
_ACK_WINDOW = 60
_ACK_BUDGET = 2


class Client(Protocol):
    @property
    def auth_code(self) -> int | None: ...

    async def call(self, method: str, params: Mapping[str, VkParam]) -> object: ...


@dataclass(frozen=True, slots=True)
class MenuReply:
    text: str = field(repr=False)
    bind: Callable[[int], bool] = field(repr=False)
    keyboard: str | None = field(default=None, repr=False)
    authorize: Callable[[], Awaitable[bool]] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ReviewNotice:
    peer_id: int
    event_id: int
    menu: MenuReply = field(repr=False)
    recovery: bool = False


@dataclass(frozen=True, slots=True)
class LogProbe:
    peer_id: int
    key: str = field(repr=False)
    menu: MenuReply = field(repr=False)
    commit: Callable[[], Awaitable[bool]] = field(repr=False)
    authorize_scope: Callable[[sqlite3.Connection, float], bool] = field(repr=False)
    complete: Callable[[OperationStatus], Awaitable[None]] = field(repr=False)


def reply_key(claim: InboxClaim, index: int) -> str:
    return operation_key("inbox-reply", claim.delivery_key, str(index), claim.peer_id)


def delivered_cmid(result: object, peer_id: int) -> int | None:
    if not isinstance(result, list) or len(result) != 1 or not isinstance(row := result[0], dict):
        return None
    cmid = row.get("conversation_message_id")
    message_id = row.get("message_id")
    if (
        type(row.get("peer_id")) is int and row["peer_id"] == peer_id and "error" not in row
        and type(message_id) is int and 0 <= message_id < 2**63
        and type(cmid) is int and 0 < cmid < 2**63
    ):
        return cmid
    return None


def split_text(text: str) -> tuple[str, ...]:
    """Split at line boundaries where possible; never split a UTF-16 surrogate pair."""
    parts: list[str] = []
    while text and len(parts) < _MAX_PARTS:
        units, newline = 0, 0
        for index, char in enumerate(text):
            units += 2 if ord(char) > 0xFFFF else 1
            if units > _MAX_MESSAGE_UNITS:
                cut = newline or index
                parts.append(text[:cut])
                text = text[cut:]
                break
            if char == "\n":
                newline = index + 1
        else:
            return (*parts, text)
    if text:
        parts[-1] = parts[-1][:-1] + "…"
    return tuple(parts)


class ReplyQueue(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    async def complete(self, claim: InboxClaim, replies: Sequence[str | MenuReply]) -> bool:
        """Commit pending send intents together with the fenced inbox completion."""
        return await self._run(lambda conn, now: self.complete_in_transaction(
            conn, now, claim, replies,
        ))

    async def complete_link(self, claim: InboxClaim, replies: Sequence[str]) -> bool:
        """Allow a plain setup response even if the conversation has not been connected."""
        return await self._run(lambda conn, now: self.complete_in_transaction(
            conn, now, claim, replies, link_reply=True,
        ))

    async def follow_up(
        self, claim: InboxClaim, chat: ChatRef, org_id: int, replies: Sequence[str],
    ) -> None:
        """Queue only non-sensitive output after an already consumed command."""
        if (chat.platform != "vk" or chat.bot_id != claim.group_id
                or chat.peer_kind != "conversation" or chat.native_peer_id != claim.peer_id
                or not isinstance(claim.event, IncomingMessage)):
            return

        def write(conn: sqlite3.Connection, now: float) -> None:
            deadline = claim.received_at + REPLY_TTL
            if now >= deadline or not _matches_scope(conn, claim.group_id, claim.peer_id,
                                                     chat.chat_id, org_id):
                return
            parts = (part for reply in replies for part in split_text(reply))
            for index, part in enumerate(parts):
                if index >= _MAX_PARTS:
                    break
                key = f"{SCOPED_REPLY_PREFIX}{chat.chat_id}:{org_id}:{reply_key(claim, index)}"
                body = dict(peer_id=claim.peer_id, message=part,
                            dont_parse_links=1, disable_mentions=1)
                if claim.event.cmid is not None:
                    body["forward"] = json.dumps({"peer_id": claim.peer_id, "is_reply": 1,
                                                  "conversation_message_ids": [claim.event.cmid]})
                SQLiteOperations.put_in_transaction(
                    conn, now, claim.group_id, key, peer_id=claim.peer_id, method="messages.send",
                    params=body, deadline=deadline, max_attempts=1,
                )

        await self._run(write)

    async def observe_dm_permission(self, claim: InboxClaim) -> bool:
        """Consume a permission hint; denial invalidates unsent replies, not running sends."""
        event = claim.event
        if (
            not isinstance(event, DirectMessagePermission) or event.bot_id != claim.group_id
            or not 0 < claim.peer_id < CHAT_BASE
            or claim.peer_id != event.native_peer_id or claim.peer_id != event.native_author_id
            or type(event.allowed) is not bool
        ):
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return False
            if not event.allowed:
                conn.execute(
                    """UPDATE vk_operations SET status = 'failed', params_json = NULL,
                            claim_token = NULL, claim_expires_at = NULL, finished_at = ?
                       WHERE group_id = ? AND peer_id = ? AND method = 'messages.send'
                         AND status IN ('queued', 'claimed')""",
                    (now, claim.group_id, claim.peer_id),
                )
            return True

        return await self._run(write)

    @staticmethod
    def complete_in_transaction(
        conn: sqlite3.Connection, now: float, claim: InboxClaim, replies: Sequence[str | MenuReply],
        *, link_reply: bool = False,
    ) -> bool:
        event = claim.event
        if (
            not isinstance(event, (IncomingMessage, ButtonPress)) or event.bot_id != claim.group_id
            or event.native_peer_id != claim.peer_id or event.native_author_id <= 0
        ):
            raise ValueError("Invalid VK reply scope")
        if link_reply and (not isinstance(event, IncomingMessage) or claim.peer_id <= CHAT_BASE
                           or any(not isinstance(reply, str) for reply in replies)):
            raise ValueError("Invalid VK link reply")
        parts: list[tuple[str, MenuReply | None]] = []
        for reply in replies[:_MAX_PARTS]:
            if isinstance(reply, MenuReply):
                if split_text(reply.text) != (reply.text,) or len(replies) != 1:
                    raise ValueError("VK menu must fit one message")
                parts.append((reply.text, reply))
            else:
                parts.extend((part, None) for part in split_text(reply))

        if not SQLiteInbox.finish_in_transaction(conn, now, claim):
            return False
        deadline = claim.received_at + REPLY_TTL
        if now >= deadline:
            return True  # Never send stale command output after an outage.
        for index, (part, menu) in enumerate(parts[:_MAX_PARTS]):
            body = dict(message=part, dont_parse_links=1, disable_mentions=1)
            if menu is not None:
                body["peer_ids"] = [claim.peer_id]
                if menu.keyboard is not None:
                    body["keyboard"] = menu.keyboard
            else:
                body["peer_id"] = claim.peer_id
            if menu is None and isinstance(event, IncomingMessage) and event.cmid is not None:
                body["forward"] = json.dumps({"peer_id": claim.peer_id, "is_reply": 1,
                                              "conversation_message_ids": [event.cmid]})
            key = (LINK_REPLY_PREFIX if link_reply else "") + reply_key(claim, index)
            SQLiteOperations.put_in_transaction(
                conn, now, claim.group_id, key, peer_id=claim.peer_id,
                method="messages.send", params=body, deadline=deadline, max_attempts=1,
            )
        return True


def _matches_scope(conn, group_id: int, peer_id: int, chat_id: int, org_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM chats WHERE platform = 'vk' AND bot_id = ? AND native_peer_id = ? "
        "AND chat_id = ? AND org_id = ? AND peer_kind = 'conversation' AND enabled = 1",
        (group_id, peer_id, chat_id, org_id),
    ).fetchone() is not None


def follow_up_in_scope(conn: sqlite3.Connection, now: float, op: Operation) -> bool:
    key = op.operation_key
    if (op.method != "messages.send" or not key.startswith(SCOPED_REPLY_PREFIX)
            or now >= op.deadline):
        return False
    scope = re.fullmatch(r"(-[0-9]{16}):([1-9][0-9]{0,18}):[a-f0-9]{64}",
                         key[len(SCOPED_REPLY_PREFIX):])
    return (scope is not None and (org_id := int(scope[2])) < 2**63
            and _matches_scope(conn, op.group_id, op.peer_id, int(scope[1]), org_id))


async def observe_outgoing(operations: SQLiteOperations, claim: InboxClaim) -> None:
    """Settle only an unconfirmed ordinary send; never enable a menu or schedule a delete."""
    event = claim.event
    if (
        type(event) is not OutgoingMessage or event.bot_id != claim.group_id
        or event.native_peer_id != claim.peer_id or event.native_author_id != -claim.group_id
        or type(event.random_id) is not int or event.random_id == 0
        or type(event.cmid) is not int or event.cmid <= 0
        or type(event.occurred_at) is not int
    ):
        return

    def settle(conn: sqlite3.Connection, now: float) -> None:
        if not SQLiteInbox.owns_in_transaction(conn, now, claim):
            return
        row = conn.execute(
            """SELECT operation_key, params_json FROM vk_operations
               WHERE group_id = ? AND peer_id = ? AND random_id = ?
                 AND method = 'messages.send' AND status = 'unknown' AND attempts > 0
                 AND ? BETWEEN CAST(created_at AS INTEGER) AND deadline
                 AND ? <= deadline + ?""",
            (claim.group_id, claim.peer_id, event.random_id, event.occurred_at, now, REPLY_TTL),
        ).fetchone()
        if row is not None:
            params = json.loads(row["params_json"])
            if (params.get("peer_id") == claim.peer_id and "peer_ids" not in params
                    and "keyboard" not in params and "attachment" not in params
                    and params.get("message") == event.text):
                conn.execute(
                    """UPDATE vk_operations SET status = 'succeeded', finished_at = ?,
                       params_json = NULL WHERE group_id = ? AND operation_key = ?""",
                    (now, claim.group_id, row["operation_key"]),
                )
        SQLiteInbox.finish_in_transaction(conn, now, claim)

    await operations._run(settle)


async def observe_own_edit(operations: SQLiteOperations, claim: InboxClaim) -> None:
    """Reconcile observed plain text, not the disposition of keyboards or attachments."""
    event = claim.event
    if (
        type(event) is not IncomingEdit or event.bot_id != claim.group_id
        or event.native_peer_id != claim.peer_id or event.native_author_id != -claim.group_id
        or type(event.cmid) is not int or event.cmid <= 0
        or type(event.update_time) is not int or type(event.occurred_at) is not int
        or event.update_time <= event.occurred_at
    ):
        return

    def settle(conn: sqlite3.Connection, now: float) -> None:
        if not SQLiteInbox.owns_in_transaction(conn, now, claim):
            return
        rows = conn.execute(
            """SELECT operation_key, status, params_json FROM vk_operations
               WHERE group_id = ? AND peer_id = ? AND method = 'messages.edit'
                 AND status IN ('running', 'unknown') AND attempts > 0
                 AND created_at < ? AND ? <= deadline AND ? <= deadline + ?
                 AND json_extract(params_json, '$.cmid') = ? LIMIT 2""",
            (claim.group_id, claim.peer_id, event.update_time, event.update_time, now, REPLY_TTL,
             event.cmid),
        ).fetchall()
        if len(rows) == 1 and rows[0]["status"] == "unknown":
            params = json.loads(rows[0]["params_json"])
            if (params.keys() <= {"peer_id", "cmid", "message", "dont_parse_links",
                                  "disable_mentions"} and params.get("peer_id") == claim.peer_id
                    and params.get("message") == event.text):
                # This confirms the observed text only; it does not authorize follow-on effects.
                conn.execute(
                    """UPDATE vk_operations SET status = 'succeeded', finished_at = ?,
                       params_json = NULL WHERE group_id = ? AND operation_key = ?""",
                    (now, claim.group_id, rows[0]["operation_key"]),
                )
        SQLiteInbox.finish_in_transaction(conn, now, claim)

    await operations._run(settle)


async def neutral_ack(
    client: Client, claim: InboxClaim, *, clock: Callable[[], float] = time.time,
) -> bool:
    """Acknowledge this click, not its action; a missing ACK grants no authority."""
    event = claim.event
    remaining = claim.received_at + _ACK_WINDOW - clock()
    if (
        not isinstance(event, ButtonPress) or event.bot_id != claim.group_id or remaining <= 0
        or event.native_peer_id != claim.peer_id or event.native_author_id <= 0
    ):
        return False
    try:
        response = await asyncio.wait_for(client.call("messages.sendMessageEventAnswer", {
            "peer_id": claim.peer_id, "user_id": event.native_author_id, "event_id": event.event_id,
        }), timeout=min(remaining, _ACK_BUDGET))
    except VkAuthError:
        raise
    except (VkError, asyncio.TimeoutError):
        return False
    return type(response) is int and response == 1
