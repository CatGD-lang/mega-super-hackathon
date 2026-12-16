"""Capture VK originals from explicitly selected, linked conversations only."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.db.vk_storage.ingress import _SQLiteStore
from app.db.vk_storage.scoped import ChatRef
from app.services.feed_policy import RETENTION_SECONDS
from app.vk.transport.events import IncomingMessage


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

    async def capture(self, chat: ChatRef, event: IncomingMessage) -> FeedNotice | None:
        if (
            type(event) is not IncomingMessage or chat.platform != "vk"
            or chat.bot_id != self._bot_id or event.bot_id != self._bot_id
            or chat.peer_kind != "conversation" or chat.native_peer_id != event.native_peer_id
            or event.native_peer_id not in self._peers or event.native_author_id <= 0
            or event.cmid is None or event.occurred_at is None
        ):
            return None
        reply = event.reply
        if reply is not None and reply.native_peer_id != event.native_peer_id:
            reply = None
        has_media = bool(event.media_refs)

        def insert(conn, now):
            if not now - RETENTION_SECONDS < event.occurred_at <= now + 60:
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
                    event.text or ("Вложение VK" if has_media else ""),
                    reply.cmid if reply else None, reply.native_author_id if reply else None,
                    event.global_id, int(not event.text and has_media),
                    chat.chat_id, self._bot_id, event.native_peer_id,
                ),
            ).fetchone()
            return None if row is None else FeedNotice(chat.chat_id, row["org_id"], event.cmid)

        notice = await self._run(insert)
        if notice is not None and self._publisher is not None:
            self._publisher.publish(notice.chat_id, notice.org_id, notice.message_id, 0)
        return notice
