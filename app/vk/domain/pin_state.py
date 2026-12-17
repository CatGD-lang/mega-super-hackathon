"""Read-only observations of a displayed VK pin, never a complete pin inventory."""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import _chat
from app.db.vk_storage.scoped import ChatRef, ScopedStore
from app.vk.domain.membership import MethodClient, matches_event
from app.vk.transport.errors import VkAuthError, VkError
from app.vk.transport.events import ServiceAction

ACTIONS = frozenset({"chat_pin_message", "chat_unpin_message"})
_MAX_ENTRIES = 512
_OBSERVATION_TTL = 60


@dataclass(frozen=True, slots=True)
class ObservedPin:
    cmid: int
    org_id: int
    generation: int
    expires_at: float


class PinState(_SQLiteStore):
    def __init__(
        self, path: str | Path, store: ScopedStore, client: MethodClient, *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._store, self._client = store, client
        self._observed: OrderedDict[ChatRef, tuple[int, ObservedPin | None]] = OrderedDict()

    @staticmethod
    def _generation(conn: sqlite3.Connection, chat: ChatRef) -> int | None:
        row = conn.execute(
            "SELECT generation FROM vk_poll_cursor WHERE group_id = ? AND ts IS NOT NULL "
            "AND gap_reason IS NULL", (chat.bot_id,),
        ).fetchone()
        return row[0] if row is not None else None

    async def current(self, chat: ChatRef) -> ObservedPin | None:
        """A hint only: not authority for a targeted unpin or proof of a single pin."""
        entry = self._observed.get(chat)
        if entry is None or (pin := entry[1]) is None:
            return None

        def valid(conn: sqlite3.Connection, now: float) -> bool:
            row = _chat(conn, chat)
            return (now < pin.expires_at and row is not None and row["org_id"] == pin.org_id
                    and self._generation(conn, chat) == pin.generation)

        if await self._run(valid, write=False) and self._observed.get(chat) is entry:
            return pin
        return None

    async def observe(self, claim: InboxClaim, chat: ChatRef, event: ServiceAction) -> None:
        if (
            event is not claim.event or event.action not in ACTIONS
            or not matches_event(event, chat, self._store.bot_id)
            or claim.group_id != chat.bot_id or claim.peer_id != chat.native_peer_id
            or chat.peer_kind != "conversation"
        ):
            return

        def candidate(conn: sqlite3.Connection, now: float) -> tuple[int, int] | None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] is None
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return None
            generation = self._generation(conn, chat)
            return (row["org_id"], generation) if generation is not None else None

        context = await self._run(candidate, write=False)
        confirmed = (context is not None and event.action == "chat_pin_message"
                     and type(event.target_cmid) is int and 0 < event.target_cmid < 2**63
                     and await self._displayed(chat, event.target_cmid))

        def complete(conn: sqlite3.Connection, now: float) -> tuple[bool, ObservedPin | None]:
            fresh = candidate(conn, now)
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return False, None
            if confirmed and fresh == context and now < claim.received_at + _OBSERVATION_TTL:
                return True, ObservedPin(event.target_cmid, *context, now + _OBSERVATION_TTL)
            return True, None

        settled, pin = await self._run(complete)
        existing = self._observed.get(chat)
        if not settled or existing is not None and existing[0] >= claim.ingest_seq:
            return
        self._observed[chat] = (claim.ingest_seq, pin)
        self._observed.move_to_end(chat)
        if len(self._observed) > _MAX_ENTRIES:
            self._observed.popitem(last=False)

    async def _displayed(self, chat: ChatRef, cmid: int) -> bool:
        try:
            result = await self._client.call(
                "messages.getConversationsById", {"peer_ids": [chat.native_peer_id]},
            )
        except VkAuthError:
            raise
        except VkError:
            return False
        if (not isinstance(result, dict) or type(result.get("count")) is not int
                or result["count"] != 1):
            return False
        items = result.get("items")
        if (not isinstance(items, list) or len(items) != 1
                or not isinstance(row := items[0], dict)):
            return False
        peer, settings = row.get("peer"), row.get("chat_settings")
        if (not isinstance(peer, dict) or peer.get("type") != "chat"
                or type(peer.get("id")) is not int or peer["id"] != chat.native_peer_id
                or not isinstance(settings, dict) or settings.get("state") != "in"):
            return False
        pin = settings.get("pinned_message")
        return (isinstance(pin, dict) and type(pin.get("conversation_message_id")) is int
                and pin["conversation_message_id"] == cmid
                and ("peer_id" not in pin or type(pin["peer_id"]) is int
                     and pin["peer_id"] == chat.native_peer_id))
