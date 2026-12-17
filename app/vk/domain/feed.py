"""Capture VK originals from explicitly selected, linked conversations only."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.scoped import ChatRef
from app.services.feed_policy import RETENTION_SECONDS
from app.vk.transport.events import IncomingMessage

_ATTACHMENT_LABELS = {
    "photo": "Фото VK", "video": "Видео VK", "doc": "Документ VK",
    "gif": "Анимация VK", "audio": "Аудио VK", "audio_message": "Голосовое сообщение VK",
    "sticker": "Стикер VK", "poll": "Опрос VK", "geo": "Место VK", "link": "Ссылка VK",
}


def _attachment_label(event: IncomingMessage) -> str:
    # Never echo URLs, filenames, profile details, or an unrecognized wire type.
    return " · ".join(dict.fromkeys(
        _ATTACHMENT_LABELS.get(ref.kind, "Вложение VK") for ref in event.media_refs
    ))


@dataclass(frozen=True, slots=True)
class FeedNotice:
    chat_id: int
    org_id: int
    message_id: int


class Publisher(Protocol):
    def publish(self, chat_id: int, org_id: int, message_id: int, edit_id: int) -> None: ...


class FeedCapture(_SQLiteStore):
    def __init__(
        self, path: str | Path, *, bot_id: int, peers: frozenset[int],
        publisher: Publisher | None = None, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._bot_id = bot_id
        self._peers = peers
        self._publisher = publisher

    async def capture(self, chat: ChatRef, claim: InboxClaim) -> FeedNotice | None:
        """Publish the original before command handling; replay cannot rewrite it."""
        event = claim.event
        if (
            type(event) is not IncomingMessage or chat.platform != "vk"
            or chat.bot_id != self._bot_id or event.bot_id != self._bot_id
            or claim.group_id != self._bot_id or claim.peer_id != event.native_peer_id
            or chat.peer_kind != "conversation" or chat.native_peer_id != event.native_peer_id
            or event.native_peer_id not in self._peers or event.native_author_id <= 0
            or event.cmid is None or event.occurred_at is None
        ):
            return None
        reply = event.reply
        if reply is not None and reply.native_peer_id != event.native_peer_id:
            reply = None
        label = "" if event.text else _attachment_label(event)

        def insert(conn: sqlite3.Connection, now: float) -> FeedNotice | None:
            if (not now - RETENTION_SECONDS < event.occurred_at <= now + 60
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return None
            row = conn.execute(
                """INSERT INTO message_feed(
                       platform, chat_id, message_id, org_id, chat_title, user_id, created_at,
                       text, reply_to_message_id, reply_to_user_id, native_message_id,
                       is_content_label
                   ) SELECT 'vk', c.chat_id, ?, c.org_id, c.title, ?, ?, ?, ?, ?, ?, ?
                   FROM chats c JOIN message_feed_groups m
                       ON m.platform = c.platform AND m.chat_id = c.chat_id
                   JOIN portal_orgs o ON o.id = c.org_id
                   WHERE c.platform = 'vk' AND c.chat_id = ? AND c.bot_id = ?
                     AND c.native_peer_id = ? AND c.peer_kind = 'conversation' AND c.enabled = 1
                   ON CONFLICT(platform, chat_id, message_id) DO NOTHING RETURNING org_id""",
                (
                    event.cmid, event.native_author_id, event.occurred_at,
                    event.text or label,
                    reply.cmid if reply else None, reply.native_author_id if reply else None,
                    event.global_id, int(bool(label)),
                    chat.chat_id, self._bot_id, event.native_peer_id,
                ),
            ).fetchone()
            return None if row is None else FeedNotice(chat.chat_id, row["org_id"], event.cmid)

        notice = await self._run(insert)
        if notice is not None and self._publisher is not None:
            self._publisher.publish(notice.chat_id, notice.org_id, notice.message_id, 0)
        return notice

    async def prune(self, *, limit: int = 500) -> int:
        """Bound the VK-only maintenance transaction even when TG is not running."""
        if type(limit) is not int or not 1 <= limit <= 5000:
            raise ValueError("Invalid VK feed prune limit")

        def delete(conn: sqlite3.Connection, now: float) -> int:
            return sum(conn.execute(
                f"""DELETE FROM {table} WHERE rowid IN (
                       SELECT f.rowid FROM {table} f JOIN chats c USING (platform, chat_id)
                       WHERE f.platform = 'vk' AND f.created_at <= ? AND c.bot_id = ?
                       ORDER BY f.created_at, f.rowid LIMIT ?
                    )""",
                (int(now) - RETENTION_SECONDS, self._bot_id, limit),
            ).rowcount for table in ("message_feed_edits", "message_feed"))

        return await self._run(delete)
