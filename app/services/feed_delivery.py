"""Best-effort, loopback-only notifications about committed feed entries."""

import asyncio
import logging
import os
from urllib.parse import urlsplit

import aiohttp

logger = logging.getLogger(__name__)
WEBHOOK_PATH = "/api/internal/messages/events"
TOKEN_HEADER = "X-Shield-Feed-Token"
TOKEN_ENV = "SHIELD_FEED_WEBHOOK_SECRET"
URL_ENV = "SHIELD_FEED_WEBHOOK_URL"


class FeedPublisher:
    def __init__(self, origin: str, secret: str, *, vk_bot_id: int | None = None) -> None:
        self.url = origin.rstrip("/") + WEBHOOK_PATH
        self.secret = secret
        self._vk_bot_id = vk_bot_id
        self._session: aiohttp.ClientSession | None = None
        self._pending: set[asyncio.Task[None]] = set()
        self._closed = False

    @classmethod
    def from_env(cls) -> "FeedPublisher | None":
        secret = os.getenv(TOKEN_ENV, "").strip()
        if not secret:
            return None
        origin = os.getenv(URL_ENV, "http://127.0.0.1:8090").strip()
        try:
            url = urlsplit(origin)
            valid = (
                url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"}
                and not url.username and url.password is None and url.path in {"", "/"}
                and not url.query and not url.fragment and url.port != 0
            )
        except ValueError:
            valid = False
        if not valid:
            logger.warning("feed: %s must be a loopback HTTP origin; delivery disabled", URL_ENV)
            return None
        return cls(origin, secret)

    def publish(self, chat_id: int, org_id: int, message_id: int, edit_id: int) -> None:
        if self._closed or len(self._pending) >= 64:
            return
        task = asyncio.create_task(self._post(chat_id, org_id, message_id, edit_id))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _post(self, chat_id: int, org_id: int, message_id: int, edit_id: int) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5))
        payload: dict[str, int | str] = {
            "chat_id": chat_id, "org_id": org_id, "message_id": message_id, "edit_id": edit_id,
        }
        if self._vk_bot_id is not None:
            payload.update(platform="vk", bot_id=self._vk_bot_id)
        try:
            async with self._session.post(
                self.url,
                headers={TOKEN_HEADER: self.secret},
                json=payload,
                allow_redirects=False,
            ) as response:
                if response.status != 204:
                    logger.debug("feed: webhook returned %s", response.status)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            logger.debug("feed: webhook notification not delivered")

    async def close(self) -> None:
        self._closed = True
        pending = tuple(self._pending)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._session is not None:
            await self._session.close()
