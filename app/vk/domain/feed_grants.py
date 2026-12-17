"""Short-lived panel eligibility from the current VK worker, not browser permissions."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.db.vk_storage.ingress import SQLiteInbox, _SQLiteStore
from app.db.vk_storage.scoped import ChatRef
from app.vk.domain.membership import Directory
from app.vk.transport.inbox import PollLease

REFRESH_INTERVAL = 4
_PROBE_BATCH = 4
_PROBE_AGAIN = 30
_PROBE_TIMEOUT = 5
_GRANT_TTL = 75
_STREAM_TTL = 75

# The same live scope predicate is used at HTTP admission and at dispatch.
LIVE_GRANTS = """FROM vk_feed_grants v
    JOIN vk_poll_cursor p ON p.group_id=v.bot_id AND p.epoch=v.epoch
    JOIN chats c ON c.chat_id=v.chat_id AND c.bot_id=v.bot_id AND c.org_id=v.org_id
    JOIN message_feed_groups g ON g.platform=c.platform AND g.chat_id=c.chat_id
    WHERE c.platform='vk' AND c.peer_kind='conversation' AND c.enabled=1
      AND p.lease_expires_at>? AND v.checked_at>? AND v.admin=1"""
_STREAM = "p.last_live_poll_at > ? AND p.gap_reason IS NULL"
ACTION_COLUMNS = f"v.delete_for_all, v.pin, ({_STREAM}) AND v.delete_for_all, ({_STREAM})"


def live_window(now: float) -> tuple[float, float, float, float]:
    return now - _STREAM_TTL, now - _STREAM_TTL, now, now - _GRANT_TTL


def panel_actions(delete: bool, pin: bool, mute: bool, ban: bool) -> frozenset[str]:
    # Mute and ban only cover events the running bot actually receives.
    actions = {"kick", "unmute", "unban"}
    if delete:
        actions.add("delete")
    if pin:
        actions.add("pin")
    if mute:
        actions.add("mute")
    if ban:
        actions.add("ban")
    return frozenset(actions)


class FeedGrantObserver(_SQLiteStore):
    def __init__(
        self, path: Path, directory: Directory, lease: PollLease, *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory, self._lease = directory, lease

    async def allows(self, chat: ChatRef, org_id: int, action: str) -> bool:
        return await self._run(lambda conn, now: self.allows_in_transaction(conn, now, chat, org_id, action),
                               write=False)

    def allows_in_transaction(
        self, conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int, action: str,
    ) -> bool:
        if chat.bot_id != self._lease.group_id:
            return False
        row = conn.execute(
            f"SELECT {ACTION_COLUMNS} {LIVE_GRANTS} AND v.bot_id=? AND v.chat_id=? AND v.org_id=? "
            "AND c.native_peer_id=? AND v.epoch=?",
            (*live_window(now), chat.bot_id, chat.chat_id, org_id, chat.native_peer_id, self._lease.epoch),
        ).fetchone()
        return row is not None and action in panel_actions(*row)

    async def refresh(self) -> None:
        group = self._lease.group_id

        def due(conn: sqlite3.Connection, now: float) -> list[sqlite3.Row]:
            if SQLiteInbox._active(conn, self._lease, now) is None:
                return []
            return conn.execute(
                """SELECT c.chat_id,c.native_peer_id,c.org_id FROM chats c
                    JOIN message_feed_groups g USING (platform,chat_id)
                    JOIN portal_orgs o ON o.id=c.org_id
                    LEFT JOIN vk_feed_grants v ON v.chat_id=c.chat_id AND v.bot_id=c.bot_id
                      AND v.epoch=? AND v.org_id=c.org_id
                    WHERE c.platform='vk' AND c.bot_id=? AND c.peer_kind='conversation'
                      AND c.enabled=1 AND (v.checked_at IS NULL OR v.checked_at<=?)
                    ORDER BY v.checked_at, c.updated_at DESC, c.chat_id LIMIT ?""",
                (self._lease.epoch, group, now - _PROBE_AGAIN, _PROBE_BATCH),
            ).fetchall()

        for chat_id, peer_id, org_id in await self._run(due, write=False):
            await self._observe(ChatRef("vk", chat_id, group, peer_id, "conversation"), org_id)

    async def _observe(self, chat: ChatRef, org_id: int) -> None:
        admin = delete = pin = False
        try:
            async with asyncio.timeout(_PROBE_TIMEOUT):
                admin = await self._directory.verify_bot_admin(chat, for_connection=True)
                if admin:
                    delete, pin = await self._directory.panel_acl(chat)
        except TimeoutError:
            admin = False

        def save(conn: sqlite3.Connection, now: float) -> None:
            if SQLiteInbox._active(conn, self._lease, now) is None:
                return
            conn.execute(
                """INSERT INTO vk_feed_grants
                       (bot_id,chat_id,org_id,epoch,checked_at,admin,delete_for_all,pin)
                   SELECT c.bot_id,c.chat_id,c.org_id,?,?,?,?,? FROM chats c
                   JOIN message_feed_groups g USING (platform,chat_id)
                   JOIN portal_orgs o ON o.id=c.org_id
                   WHERE c.platform='vk' AND c.bot_id=? AND c.chat_id=? AND c.org_id=?
                     AND c.native_peer_id=? AND c.peer_kind='conversation' AND c.enabled=1
                   ON CONFLICT(bot_id,chat_id) DO UPDATE SET org_id=excluded.org_id,
                     epoch=excluded.epoch,checked_at=excluded.checked_at,admin=excluded.admin,
                     delete_for_all=excluded.delete_for_all,pin=excluded.pin""",
                (self._lease.epoch, now, admin, admin and delete, admin and pin,
                 chat.bot_id, chat.chat_id, org_id, chat.native_peer_id),
            )

        await self._run(save)
