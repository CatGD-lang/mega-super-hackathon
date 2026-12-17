"""Bounded refresh of portal avatars for one VK community's private users."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeGuard
from urllib.parse import urlsplit

from app.db.vk_storage.ingress import _SQLiteStore
from app.services.profile_avatar import BATCH_SIZE, MAX_AVATAR_BYTES, REFRESH_SECONDS
from app.vk.domain.delivery import Client
from app.vk.transport.errors import VkAuthError
from app.vk.transport.events import CHAT_BASE

logger = logging.getLogger(__name__)
POLL_SECONDS = 30
_USER_TIMEOUT_SECONDS = 5.0
_PHOTO_HOST = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:userapi\.com|vkuser\.net)"
)


def _trusted_photo_url(url: object) -> TypeGuard[str]:
    if (
        not isinstance(url, str) or not url.startswith("https://") or len(url) > 2048
        or "#" in url or "\\" in url or any(not 33 <= ord(c) <= 126 for c in url)
    ):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    # Match the entire authority: no credentials, ports, IPs, or trailing dot.
    return (
        len(parsed.netloc) <= 253 and _PHOTO_HOST.fullmatch(parsed.netloc.lower()) is not None
        and parsed.path not in ("", "/")
    )


class AvatarRefresh(_SQLiteStore):
    """Use a same-community API client and live DM policy (e.g. Workers._dm_allowed).

    ``download`` accepts the approved HTTPS URL and returns ``(safe_mime, bytes)``
    or None. It is responsible for a bounded, credential-free fetch, public-address
    enforcement at connect time, no redirects and MIME/content validation. The
    cache has no MIME column and the portal serves JPEG, so only JPEG is stored.
    """

    def __init__(
        self, path: str | Path, *, bot_id: int, client: Client,
        dm_allowed: Callable[[int], Awaitable[bool]],
        download: Callable[[str], Awaitable[tuple[str, bytes] | None]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        if type(bot_id) is not int or not 0 < bot_id <= 2**63 - 1:
            raise ValueError("Invalid VK bot ID")
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._bot_id = bot_id
        self._client = client
        self._dm_allowed = dm_allowed
        self._download = download
        self._lock = asyncio.Lock()
        self._after = 0

    async def refresh(self) -> int:
        """Refresh one bounded batch; return the number of cache rows written."""
        async with self._lock:
            cutoff = int(self._clock()) - REFRESH_SECONDS
            due = await self._run(lambda conn, _: conn.execute(
                """SELECT a.telegram_id, c.chat_id FROM portal_accounts a
                   JOIN chats c ON c.platform = a.platform AND c.native_peer_id = a.telegram_id
                   LEFT JOIN portal_avatars v
                     ON v.platform = a.platform AND v.telegram_id = a.telegram_id
                   WHERE a.platform = 'vk' AND c.bot_id = ? AND c.peer_kind = 'dm'
                     AND c.enabled = 1 AND a.telegram_id > ? AND a.telegram_id < ?
                     AND (v.checked_at IS NULL OR v.checked_at <= ?)
                   ORDER BY a.telegram_id LIMIT ?""",
                (self._bot_id, self._after, CHAT_BASE, cutoff, BATCH_SIZE),
            ).fetchall(), write=False)
            written = 0
            for user_id, chat_id in due:
                try:
                    photo = await asyncio.wait_for(self._photo(user_id), _USER_TIMEOUT_SECONDS)
                except VkAuthError:
                    raise
                except Exception:
                    # Do not log provider replies or signed media URLs in exceptions.
                    logger.debug("VK: portal avatar refresh not confirmed")
                    photo = None
                if photo is not None and await self._save(user_id, chat_id, photo, cutoff):
                    written += 1
            # Failure must not mark old bytes fresh, nor starve later principals.
            self._after = due[-1][0] if len(due) == BATCH_SIZE else 0
            return written

    async def _photo(self, user_id: int) -> bytes | None:
        if await self._dm_allowed(user_id) is not True:
            return None
        response = await self._client.call("users.get", {
            "user_ids": user_id, "fields": "photo_50,has_photo", "from_group_id": self._bot_id,
        })
        if not isinstance(response, list) or len(response) != 1:
            return None
        row = response[0]
        if (
            not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] != user_id
            or "deactivated" in row or "error" in row or row.get("hidden", 0) != 0
            or (
                row.get("is_closed", False) is not False
                and row.get("can_access_closed") is not True
            )
            or type(row.get("has_photo")) is not int or row["has_photo"] != 1
        ):
            return None
        url = row.get("photo_50")
        if not _trusted_photo_url(url):
            return None
        result = await self._download(url)
        if not isinstance(result, tuple) or len(result) != 2:
            return None
        mime, body = result
        if (
            mime != "image/jpeg" or type(body) is not bytes or len(body) > MAX_AVATAR_BYTES
            or not body.startswith(b"\xff\xd8\xff") or not body.endswith(b"\xff\xd9")
        ):
            return None
        # Revocations can arrive while a CDN request is in flight.
        return body if await self._dm_allowed(user_id) is True else None

    async def _save(self, user_id: int, chat_id: int, photo: bytes, cutoff: int) -> bool:
        def write(conn: sqlite3.Connection, now: float) -> bool:
            return conn.execute(
                """INSERT INTO portal_avatars(platform, telegram_id, photo, checked_at)
                   SELECT a.platform, a.telegram_id, ?, ? FROM portal_accounts a
                   JOIN chats c ON c.platform = a.platform AND c.native_peer_id = a.telegram_id
                   WHERE a.platform = 'vk' AND a.telegram_id = ? AND c.bot_id = ?
                     AND c.chat_id = ? AND c.peer_kind = 'dm' AND c.enabled = 1
                   ON CONFLICT(platform, telegram_id) DO UPDATE SET
                     photo = excluded.photo, checked_at = excluded.checked_at
                   WHERE portal_avatars.checked_at <= ?""",
                (photo, int(now), user_id, self._bot_id, chat_id, cutoff),
            ).rowcount == 1

        return await self._run(write)
