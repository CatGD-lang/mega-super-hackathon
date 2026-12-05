"""Проверка прав бота в чатах при старте.

Polling не должен падать, если бота удалили из чата или не выдали права:
проблема логируется, а `/diag` показывает её администратору. Сетевые
ошибки Telegram по одному чату не мешают проверить остальные.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.db.repositories import Repositories

logger = logging.getLogger(__name__)

_ADMIN_VALUES = frozenset({"administrator", "creator"})


@dataclass(frozen=True, slots=True)
class ChatRights:
    """Права бота в одном чате."""

    chat_id: int
    status: str
    can_delete: bool
    can_restrict: bool

    @property
    def ok(self) -> bool:
        return self.status in _ADMIN_VALUES and self.can_delete and self.can_restrict


async def check_chat_rights(bot: Bot, chat_id: int) -> ChatRights | None:
    """Права бота в чате; None — чат недоступен или запрос не удался."""
    try:
        member = await bot.get_chat_member(chat_id, bot.id)
    except TelegramAPIError as exc:
        logger.warning("не удалось проверить права в чате %s: %s", chat_id, exc)
        return None

    raw_status = getattr(member, "status", "unknown")
    status = str(getattr(raw_status, "value", raw_status))
    owner = status == "creator"
    return ChatRights(
        chat_id=chat_id,
        status=status,
        can_delete=owner or bool(getattr(member, "can_delete_messages", False)),
        can_restrict=owner or bool(getattr(member, "can_restrict_members", False)),
    )


async def check_startup_rights(bot: Bot, repos: Repositories) -> list[ChatRights]:
    """Проверить все включённые чаты и вернуть проблемные."""
    problems: list[ChatRights] = []
    for chat in await repos.chats.list_enabled():
        rights = await check_chat_rights(bot, chat.chat_id)
        if rights is None:
            problems.append(ChatRights(chat.chat_id, "unknown", False, False))
            continue
        if rights.ok:
            continue

        problems.append(rights)
        logger.warning(
            "бот не может модерировать чат %s: статус %s, удаление %s, ограничение %s",
            chat.chat_id,
            rights.status,
            rights.can_delete,
            rights.can_restrict,
        )
    return problems
