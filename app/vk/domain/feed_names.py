"""Best-effort display names for authors in retained, linked VK feeds."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.db.vk_storage.ingress import _SQLiteStore
from app.services.feed_policy import RETENTION_SECONDS
from app.vk.domain.delivery import Client
from app.vk.transport.errors import VkAuthError, VkError
from app.vk.transport.events import CHAT_BASE

logger = logging.getLogger(__name__)
POLL_SECONDS = 30
_REFRESH_SECONDS = 86400
_BATCH = 100


def _names(response: list, requested: list[int]) -> dict[int, str]:
    wanted = set(requested)
    seen = set()
    names = {}
    for row in response:
        uid = row.get("id") if isinstance(row, dict) else None
        if type(uid) is not int or uid not in wanted:
            continue
        if uid in seen:
            names.pop(uid, None)
            continue
        seen.add(uid)
        if any(key in row for key in ("deactivated", "error")) or row.get("hidden", 0) != 0:
            continue
        parts = [row.get("first_name"), row.get("last_name")]
        if not all(isinstance(part, str) and len(part) <= 128 for part in parts):
            continue
        name = " ".join(" ".join(parts).split())
        if name and len(name) <= 160:
            names[uid] = name
    return names


class FeedNames(_SQLiteStore):
    def __init__(
        self, path: str | Path, *, bot_id: int, peers: frozenset[int] | None, client: Client,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._bot_id, self._client = bot_id, client
        self._peers = None if peers is None else sorted(peers)

    def _due(self, conn: sqlite3.Connection, now: float) -> set[tuple[int, int]]:
        peers = self._peers or []
        marks = ",".join("?" for _ in peers)
        peer_filter = "" if self._peers is None else f"AND c.native_peer_id IN ({marks})"
        return {tuple(row) for row in conn.execute(
            f"""WITH visible AS (
                    SELECT f.org_id, f.user_id, f.reply_to_user_id, f.created_at
                    FROM chats c JOIN message_feed_groups g USING (platform, chat_id)
                    JOIN message_feed f ON f.platform = c.platform
                      AND f.chat_id = c.chat_id AND f.org_id = c.org_id
                    WHERE c.platform = 'vk' AND c.bot_id = ? AND c.enabled = 1
                       AND c.peer_kind = 'conversation' {peer_filter}
                      AND f.created_at > ?
                ), authors AS (
                    SELECT org_id, user_id, created_at FROM visible
                    UNION ALL SELECT org_id, reply_to_user_id, created_at FROM visible
                )
                SELECT a.org_id, a.user_id FROM authors a
                LEFT JOIN vk_feed_names n ON n.bot_id = ? AND n.org_id = a.org_id
                                        AND n.user_id = a.user_id
                WHERE a.user_id > 0 AND a.user_id < ?
                  AND (n.checked_at IS NULL OR n.checked_at <= ?)
                GROUP BY a.org_id, a.user_id
                ORDER BY MAX(a.created_at) DESC, a.org_id, a.user_id LIMIT ?""",
             (self._bot_id, *peers, int(now) - RETENTION_SECONDS, self._bot_id,
             CHAT_BASE, int(now) - _REFRESH_SECONDS, _BATCH),
        )}

    async def refresh(self) -> None:
        if self._peers == []:
            return
        due = await self._run(self._due, write=False)
        requested = sorted({uid for _, uid in due})
        if not requested:
            return
        try:
            response = await self._client.call("users.get", {
                "user_ids": requested, "from_group_id": self._bot_id,
            })
        except VkAuthError:
            raise
        except VkError:
            logger.debug("VK: feed names not refreshed")
            return
        if not isinstance(response, list) or len(response) > len(requested):
            return
        names = _names(response, requested)

        def save(conn: sqlite3.Connection, now: float) -> None:
            # Recheck the live feed scope after the provider request, before writing names.
            conn.executemany(
                """INSERT INTO vk_feed_names(bot_id, org_id, user_id, full_name, checked_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT(bot_id, org_id, user_id) DO UPDATE
                   SET full_name = excluded.full_name, checked_at = excluded.checked_at""",
                ((self._bot_id, org, uid, names.get(uid), int(now))
                 for org, uid in sorted(due & self._due(conn, now))),
            )

        await self._run(save)

    async def prune(self) -> None:
        await self._run(lambda conn, now: conn.execute(
            """DELETE FROM vk_feed_names WHERE rowid IN (
                   SELECT rowid FROM vk_feed_names WHERE bot_id = ? AND checked_at <= ?
                   ORDER BY checked_at LIMIT 500
               )""",
            (self._bot_id, int(now) - RETENTION_SECONDS),
        ))
