"""Read private case text only for the current authorized caller's VK DM."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from pathlib import Path

from app.commands import Access
from app.db.incident_text_store import RETENTION_SETTING, clip_text, retention_seconds
from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.texts import queue as texts
from app.vk.domain.commands import render_plain
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue, ReviewNotice
from app.vk.domain.membership import Directory, is_human
from app.vk.domain.presentation import template


@dataclass(frozen=True, slots=True)
class CaseDelivery:
    source: ChatRef
    case_id: int
    org_id: int
    public: tuple[str, ...]
    review: ReviewNotice | None = None


class PrivateCases(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory = directory

    async def consume(
        self, claim: InboxClaim, delivery: CaseDelivery, *, private_allowed: bool,
    ) -> tuple[bool, tuple[str, ...]] | None:
        """Consume the command and return whether text exists and any allowed DM parts."""
        chat = delivery.source
        access = await self._access(claim, chat)
        if access < Access.AUDITOR:
            return None

        def write(conn: sqlite3.Connection, now: float) -> tuple[bool, tuple[str, ...]] | None:
            if not self._current(conn, now, claim, delivery, access):
                return None
            if conn.execute(
                "SELECT 1 FROM events WHERE platform = 'vk' AND bot_id = ? AND chat_id = ? "
                "AND org_id = ? AND id = ?", (chat.bot_id, chat.chat_id, delivery.org_id,
                                              delivery.case_id),
            ).fetchone() is None or not ReplyQueue.complete_in_transaction(conn, now, claim, ()):
                return None
            setting = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (RETENTION_SETTING,),
            ).fetchone()
            ttl = retention_seconds(setting[0] if setting is not None else None)
            case = conn.execute(
                "SELECT CASE WHEN ? THEN text END FROM incident_texts "
                "WHERE platform = 'vk' AND chat_id = ? AND event_id = ? "
                "AND created_at >= ? AND text <> ''",
                (private_allowed, chat.chat_id, delivery.case_id, int(now) - ttl),
            ).fetchone()
            if case is None:
                return False, ()
            if not private_allowed:
                return True, ()
            return True, render_plain((*delivery.public, template(texts.CASE_TEXT.format(
                text=escape(clip_text(case[0])),
            ))))

        return await self._run(write)

    async def _access(self, claim: InboxClaim, chat: ChatRef) -> Access:
        actor_id = claim.event.native_author_id
        if not _check_message(claim, chat) or not is_human(actor_id):
            return Access.ALL
        return await self._directory.conversation_access(chat, UserRef("vk", actor_id))

    async def authorize(self, claim: InboxClaim, delivery: CaseDelivery) -> bool:
        access = await self._access(claim, delivery.source)
        return access >= Access.AUDITOR and await self._run(
            lambda conn, now: self._current(conn, now, claim, delivery, access), write=False,
        )

    @staticmethod
    def _current(
        conn: sqlite3.Connection, now: float, claim: InboxClaim, delivery: CaseDelivery,
        access: Access,
    ) -> bool:
        chat = delivery.source
        row = _chat(conn, chat)
        if (row is None or row["org_id"] != delivery.org_id
                or now >= claim.received_at + REPLY_TTL):
            return False
        return access == Access.ADMIN or conn.execute(
            "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
            "AND role IN ('auditor', 'moderator')", (chat.chat_id, claim.event.native_author_id),
        ).fetchone() is not None
