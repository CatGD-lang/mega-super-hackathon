"""Verify same-org VK log routes without granting access to the source chat."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from html import escape
from pathlib import Path

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations, operation_key
from app.db.vk_storage.scoped import ChatRef, ScopedStore, UserRef
from app.texts import ru
from app.vk.domain.delivery import REPLY_TTL, LogProbe, MenuReply, ReplyQueue
from app.vk.domain.membership import Directory, is_human
from app.vk.domain.presentation import template

NO_LOG_ROUTE = "Нет подтверждённой беседы VK для журнала этой организации."


class LogRoutes(_SQLiteStore):
    def __init__(
        self, path: str | Path, store: ScopedStore, directory: Directory, *,
        peers: frozenset[int], clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._store, self._directory, self._peers = store, directory, peers

    def _valid(self, claim: InboxClaim, source: ChatRef, org_id: int | None) -> bool:
        return (org_id is not None and _check_message(claim, source)
                and is_human(claim.event.native_author_id) and claim.peer_id in self._peers)

    async def set(
        self, claim: InboxClaim, source: ChatRef, peer_id: int, *, org_id: int | None,
        access: Access,
    ) -> tuple[str, ...]:
        if not self._valid(claim, source, org_id):
            return (NO_LOG_ROUTE,)
        if peer_id == claim.peer_id or peer_id not in self._peers:
            return (NO_LOG_ROUTE,)
        dest = await self._store.resolve_chat(peer_id)
        dest_row = None if dest is None else await self._store.get_chat(dest)
        if dest_row is None or not dest_row.enabled or dest_row.org_id != org_id:
            return (NO_LOG_ROUTE,)
        actor = UserRef("vk", claim.event.native_author_id)
        if await self._directory.conversation_access(dest, actor) is not Access.ADMIN:
            return ("Назначение должен подтвердить администратор беседы журнала VK.",)
        state = await self._directory.conversation_state(dest)
        if state is None or state.state != "in":
            return (NO_LOG_ROUTE,)

        def write(conn: sqlite3.Connection, now: float) -> None:
            src = self._route(conn, source, dest, org_id)
            if (src is None or now >= claim.received_at + REPLY_TTL
                    or not self._source_access(conn, source, actor.user_id, access)):
                return
            message = template(ru.LOG_SET.replace(
                "Канал журнала подключён", "Беседа журнала подключена",
            ).format(channel_id=peer_id))
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (message,)):
                return
            conn.execute(
                "UPDATE chats SET log_channel_id = ?, updated_at = ? "
                "WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?",
                (dest.chat_id, int(now), source.bot_id, source.chat_id),
            )

        await self._run(write)
        return ()

    @staticmethod
    def _source_access(
        conn: sqlite3.Connection, source: ChatRef, actor: int, access: Access,
    ) -> bool:
        if access is Access.MODERATOR:
            return conn.execute(
                "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? "
                "AND user_id = ? AND role = 'moderator'", (source.chat_id, actor),
            ).fetchone() is not None
        return access is Access.ADMIN

    @staticmethod
    def _route(
        conn: sqlite3.Connection, source: ChatRef, dest: ChatRef, org_id: int | None,
    ) -> sqlite3.Row | None:
        src, target = _chat(conn, source), _chat(conn, dest)
        if (
            src is None or target is None or org_id is None or source.bot_id != dest.bot_id
            or src["org_id"] != org_id or target["org_id"] != org_id
        ):
            return None
        return src

    async def probe(
        self, claim: InboxClaim, source: ChatRef, *, org_id: int | None, access: Access,
    ) -> LogProbe | None:
        if org_id is None or not self._valid(claim, source, org_id):
            return None
        dest = await self._store.resolve_log_chat(source)
        if dest is None or (peer := dest.native_peer_id) not in self._peers:
            return None
        row = await self._store.get_chat(source)
        probe_text = template(ru.LOG_TEST_NOTE.format(
            title=escape(row.title if row and row.title else "Беседа VK"),
            chat_id=source.native_peer_id,
        ))
        key = operation_key("vk-log-probe", claim.delivery_key, "send", peer)
        deadline = claim.received_at + REPLY_TTL

        def route(conn: sqlite3.Connection) -> bool:
            src = self._route(conn, source, dest, org_id)
            if src is None or src["log_channel_id"] != dest.chat_id:
                return False
            return self._source_access(conn, source, claim.event.native_author_id, access)

        def authorize_scope(conn: sqlite3.Connection, now: float) -> bool:
            return now < deadline and route(conn)

        async def authorize() -> bool:
            actor = UserRef("vk", claim.event.native_author_id)
            if await self._directory.conversation_access(source, actor) < Access.MODERATOR:
                return False
            state = await self._directory.conversation_state(dest)
            if state is None or state.state != "in":
                return False
            return await self._run(authorize_scope, write=False)

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if now >= deadline or not route(conn):
                return False
            if not ReplyQueue.complete_in_transaction(conn, now, claim, ()):
                return False
            SQLiteOperations.put_in_transaction(
                conn, now, claim.group_id, key, peer_id=peer, method="messages.send",
                params={"peer_ids": [peer], "message": probe_text, "disable_mentions": 1,
                        "dont_parse_links": 1}, deadline=deadline, max_attempts=1,
            )
            return True

        async def commit() -> bool:
            return await self._run(write)

        async def complete(status: OperationStatus) -> None:
            if not await self._run(authorize_scope, write=False):
                return
            if status is OperationStatus.SUCCEEDED:
                text = ru.LOG_TEST_OK.replace("в канал", "в беседу").format(channel_id=peer)
            elif status is OperationStatus.UNKNOWN:
                text = "Не удалось подтвердить доставку пробного уведомления в беседу VK."
            else:
                text = ru.LOG_TEST_FAILED.replace("в этот канал", "в эту беседу VK")
            await ReplyQueue(self._path, clock=self._clock).follow_up(
                claim, source, org_id, (template(text),),
            )

        return LogProbe(peer, key, MenuReply(probe_text, lambda _: False, authorize=authorize),
                        commit, authorize_scope, complete)
