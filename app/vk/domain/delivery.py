"""Durable command replies and a separate neutral button acknowledgement."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.operations import SQLiteOperations, operation_key
from app.vk.transport.client import VkParam
from app.vk.transport.errors import VkAuthError, VkError
from app.vk.transport.events import ButtonPress, IncomingMessage

_MAX_MESSAGE_UNITS = 4096
_MAX_PARTS = 16
_REPLY_TTL = 90
_ACK_WINDOW = 2


class Client(Protocol):
    @property
    def auth_code(self) -> int | None: ...

    async def call(self, method: str, params: Mapping[str, VkParam]) -> object: ...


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

    async def complete(self, claim: InboxClaim, replies: Sequence[str]) -> bool:
        """Commit pending send intents together with the fenced inbox completion."""
        event = claim.event
        if (
            not isinstance(event, (IncomingMessage, ButtonPress)) or event.bot_id != claim.group_id
            or event.native_peer_id != claim.peer_id or event.native_author_id <= 0
        ):
            raise ValueError("Invalid VK reply scope")
        parts = [part for text in replies[:_MAX_PARTS] for part in split_text(text)][:_MAX_PARTS]

        def finish(conn, now):
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return False
            deadline = claim.received_at + _REPLY_TTL
            if now >= deadline:
                return True  # Never send stale command output after an outage.
            for index, part in enumerate(parts):
                body = dict(peer_id=claim.peer_id, message=part, dont_parse_links=1,
                            disable_mentions=1)
                if isinstance(event, IncomingMessage) and event.cmid is not None:
                    body["forward"] = json.dumps({"peer_id": claim.peer_id, "is_reply": 1,
                                                  "conversation_message_ids": [event.cmid]})
                SQLiteOperations.put_in_transaction(
                    conn, now, claim.group_id,
                    operation_key("inbox-reply", claim.delivery_key, str(index), claim.peer_id),
                    peer_id=claim.peer_id, method="messages.send", params=body,
                    deadline=deadline, max_attempts=1,
                )
            return True

        return await self._run(finish)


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
        }), timeout=remaining)
    except VkAuthError:
        raise
    except (VkError, asyncio.TimeoutError):
        return False
    return type(response) is int and response == 1
