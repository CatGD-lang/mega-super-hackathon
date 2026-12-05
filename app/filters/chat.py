"""Фильтр поддерживаемых чатов.

Бот модерирует только группы и супергруппы, которые сам записал в БД при
добавлении. Личные чаты и каналы пропускаются: удалять сообщения и
ограничивать участников там нельзя.

Если в конфиге задан ``ALLOWED_CHAT_IDS``, он работает как дополнительное
ограничение: пустой список означает «все группы, где есть бот».
"""

from __future__ import annotations

from aiogram.filters import BaseFilter
from aiogram.types import Message

from app.db.repositories import Repositories
from app.utils.settings import Settings

SUPPORTED_CHAT_TYPES = frozenset({"group", "supergroup"})


class SupportedChatFilter(BaseFilter):
    """Пропустить сообщение только из включённой группы/супергруппы."""

    async def __call__(
        self,
        message: Message,
        app_settings: Settings,
        repos: Repositories,
    ) -> bool:
        chat = message.chat
        if chat.type not in SUPPORTED_CHAT_TYPES:
            return False
        # Защита от петель: сообщения ботов, включая анонимных админов,
        # не анализируем и не наказываем.
        user = message.from_user
        if user is not None and getattr(user, "is_bot", False):
            return False
        if app_settings.allowed_chat_ids and chat.id not in app_settings.allowed_chat_ids:
            return False

        stored = await repos.chats.get(chat.id)
        return stored is not None and stored.enabled
