"""One bot's website-delete consumer. A durable permit precedes every send."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)

from app.db.pg.sync_outbox import SyncAction
from app.services.site_action_executor import (
    DeleteMessageBot,
    SiteDeleteUnconfirmed,
    execute_site_delete,
)

logger = logging.getLogger(__name__)


class WorkerBot(DeleteMessageBot, Protocol):
    @property
    def id(self) -> int: ...


class DeleteQueue(Protocol):
    async def claim(self, *, bot_id: int, limit: int | None = None) -> list[SyncAction]: ...

    async def begin_execution(self, action_id: int, lease_id: str) -> bool: ...

    async def complete(self, action_id: int, lease_id: str, result: str) -> SyncAction | None: ...

    async def retry(
        self,
        action_id: int,
        lease_id: str,
        reason_code: str,
        retry_after: float,
        *,
        release_hold: bool = False,
    ) -> SyncAction | None: ...

    async def fail(
        self,
        action_id: int,
        lease_id: str,
        reason_code: str,
        *,
        release_hold: bool = False,
    ) -> SyncAction | None: ...


class SyncDeleteWorker:
    def __init__(self, bot: WorkerBot, queue: DeleteQueue, *, timeout: float = 15) -> None:
        self.bot = bot
        self.queue = queue
        self.timeout = timeout

    async def run_once(self) -> bool:
        # Claim only what this worker can send now, not a batch aging in memory.
        actions = await self.queue.claim(bot_id=self.bot.id, limit=1)
        if not actions:
            return False
        (action,) = actions
        lease = action.lease_id
        if action.bot_id != self.bot.id or lease is None:
            raise RuntimeError("invalid delete queue claim")
        if not await self.queue.begin_execution(action.id, lease):
            return True
        try:
            async with asyncio.timeout(self.timeout):
                outcome = await execute_site_delete(
                    self.bot, chat_id=action.chat_id, message_id=action.message_id
                )
        except TelegramRetryAfter as exc:
            await self.queue.retry(
                action.id, lease, "flood_wait", exc.retry_after, release_hold=True
            )
        except TelegramForbiddenError:
            await self.queue.fail(action.id, lease, "forbidden", release_hold=True)
        except TelegramBadRequest:
            await self.queue.fail(action.id, lease, "rejected", release_hold=True)
        except TimeoutError:
            await self.queue.fail(action.id, lease, "timeout")
        except TelegramNetworkError:
            await self.queue.fail(action.id, lease, "network")
        except SiteDeleteUnconfirmed:
            await self.queue.fail(action.id, lease, "unconfirmed")
        except Exception:  # noqa: BLE001 - no raw Bot API details, preserve the hold
            await self.queue.fail(action.id, lease, "internal")
        else:
            await self.queue.complete(action.id, lease, outcome.value)
        return True

    async def run(self, *, idle_delay: float = 1) -> None:
        """Run until cancelled. Cancellation leaves any committed permit intact."""
        while True:
            try:
                if await self.run_once():
                    continue
            except Exception:  # noqa: BLE001 - do not expose queue or Telegram errors
                logger.warning("Website delete worker iteration failed")
            await asyncio.sleep(idle_delay)
