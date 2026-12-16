"""The shared project name, editable only by a separately configured VK owner."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.moderation import _check_message
from app.db.vk_storage.scoped import ChatRef
from app.services.branding import DEFAULT_NAME, normalize_name
from app.vk.domain.buttons import is_dm
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.transport.events import IncomingMessage


class Branding(_SQLiteStore):
    def __init__(
        self, path: str | Path, *, bot_id: int, owner_id: int | None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._bot_id, self._owner_id = bot_id, owner_id

    async def name(self) -> str:
        def read(conn: sqlite3.Connection, _now: float) -> str:
            row = conn.execute("SELECT name FROM project_branding WHERE id = 1").fetchone()
            return row[0] if row is not None else DEFAULT_NAME

        return await self._run(read, write=False)

    async def authorize_owner(self, event: IncomingMessage, chat: ChatRef) -> bool:
        return (
            is_dm(event, self._bot_id) and chat.platform == "vk" and chat.bot_id == self._bot_id
            and chat.peer_kind == "dm" and chat.native_peer_id == event.native_peer_id
            and event.native_author_id == self._owner_id
        )

    async def rename(self, claim: InboxClaim, chat: ChatRef, raw: str) -> None:
        if not _check_message(claim, chat) or not await self.authorize_owner(claim.event, chat):
            return
        name = normalize_name(raw)

        def write(conn: sqlite3.Connection, now: float) -> None:
            if now >= claim.received_at + REPLY_TTL or conn.execute(
                "SELECT 1 FROM chats WHERE platform = 'vk' AND bot_id = ? AND chat_id = ? "
                "AND native_peer_id = ? AND peer_kind = 'dm' AND enabled = 1",
                (self._bot_id, chat.chat_id, self._owner_id),
            ).fetchone() is None:
                return
            if not ReplyQueue.complete_in_transaction(
                conn, now, claim,
                ("Общее название проекта изменено. Название сообщества VK прежнее.",),
            ):
                return
            conn.execute(
                "INSERT INTO project_branding(id, name) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET name = excluded.name", (name,),
            )

        await self._run(write)
