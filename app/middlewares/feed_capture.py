"""Middleware ленты: новое сообщение группы уходит в ленту до фильтров.

Стоит первым внешним middleware сообщений, поэтому видит каждое новое
сообщение группы и супергруппы — команды, служебные «вступил в чат», обычный
текст — и всегда пропускает его дальше. Отдельный observer ``edited_message``
сохраняет новые версии, не заменяя исходное сообщение.

Уважает allowlist ``ALLOWED_CHAT_IDS`` из настроек: пустой список означает
«все группы, привязанные к организации». Итоговое решение всё равно за
атомарным ``INSERT ... SELECT``: чат без действующей организации в ленту не
попадает, даже если allowlist это разрешает.

Ошибка БД здесь не должна ломать модерацию, поэтому сбой только пишется в лог
(и один раз — про отсутствие таблиц).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject

from app.services.feed import GROUP_TYPES, FeedCaptureService, chat_type_of

logger = logging.getLogger(__name__)


class FeedCaptureMiddleware(BaseMiddleware):
    """Захват сообщений в ленту демо-сайта."""

    def __init__(self, capture: FeedCaptureService, *, edited: bool = False) -> None:
        self.capture = capture
        self.edited = edited

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and self.allowed(event, data):
            try:
                if self.edited:
                    update = data.get("event_update")
                    await self.capture.capture(
                        event, edited=True, update_id=getattr(update, "update_id", None)
                    )
                else:
                    await self.capture.capture(event)
            except Exception:  # noqa: BLE001 - лента не имеет права ломать обработку
                logger.exception("feed: захват сообщения не удался")
        return await handler(event, data)

    @staticmethod
    def allowed(message: Message, data: dict[str, Any]) -> bool:
        """Пропустить ли сообщение в ленту по типу чата и allowlist."""
        if chat_type_of(message.chat) not in GROUP_TYPES:
            return False
        settings = data.get("app_settings")
        allowed = tuple(getattr(settings, "allowed_chat_ids", ()) or ())
        return not allowed or message.chat.id in allowed


__all__ = ["FeedCaptureMiddleware"]
