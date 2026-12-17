"""Read private case text only for the current authorized caller's VK DM."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.commands import Access
from app.db.incident_text_store import RETENTION_SETTING, clip_text, retention_seconds
from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.vk.domain.commands import render_plain
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue, ReviewNotice
from app.vk.domain.membership import Directory, is_human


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
    ) -> tuple[str, ...]:
        """Consume the input before returning ephemeral DM content; never retry the send."""
        chat = delivery.source
        actor_id = claim.event.native_author_id
        if not _check_message(claim, chat) or not is_human(actor_id):
            return ()
        actor = UserRef("vk", actor_id)
        access = await self._directory.conversation_access(chat, actor)
        if access < Access.AUDITOR:
            return ()

        def write(conn: sqlite3.Connection, now: float) -> str | None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != delivery.org_id
                    or now >= claim.received_at + REPLY_TTL):
                return None
            if access != Access.ADMIN and conn.execute(
                "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
                "AND role IN ('auditor', 'moderator')", (chat.chat_id, actor_id),
            ).fetchone() is None:
                return None
            if conn.execute(
                "SELECT 1 FROM events WHERE platform = 'vk' AND bot_id = ? AND chat_id = ? "
                "AND org_id = ? AND id = ?", (chat.bot_id, chat.chat_id, delivery.org_id,
                                              delivery.case_id),
            ).fetchone() is None or not ReplyQueue.complete_in_transaction(
                conn, now, claim, delivery.public,
            ):
                return None
            if not private_allowed:
                return None
            days = conn.execute("SELECT value FROM settings WHERE key = ?", (RETENTION_SETTING,))
            setting = days.fetchone()
            ttl = retention_seconds(setting[0] if setting is not None else None)
            case = conn.execute(
                "SELECT text FROM incident_texts WHERE platform = 'vk' AND chat_id = ? "
                "AND event_id = ? AND created_at >= ?",
                (chat.chat_id, delivery.case_id, int(now) - ttl),
            ).fetchone()
            return clip_text(case[0]) if case is not None else None

        text = await self._run(write)
        return render_plain((f"Инцидент №{delivery.case_id}", text)) if text else ()
