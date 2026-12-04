"""Глобальный обработчик ошибок: логируем и не роняем polling."""

from __future__ import annotations

import logging

from aiogram.types import ErrorEvent

logger = logging.getLogger(__name__)


async def on_error(event: ErrorEvent) -> bool:
    update_id = event.update.update_id if event.update else "-"
    logger.error(
        "update %s: необработанная ошибка",
        update_id,
        exc_info=event.exception,
    )
    return True
