"""Логирование входящих update и времени обработки."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

logger = logging.getLogger(__name__)


class LoggingMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        started = time.perf_counter()
        update_id = getattr(event, "update_id", "-")
        try:
            return await handler(event, data)
        except Exception:
            logger.exception("update %s: ошибка обработки", update_id)
            raise
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.info("update %s обработан за %.1f мс", update_id, elapsed_ms)
