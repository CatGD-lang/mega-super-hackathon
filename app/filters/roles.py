"""Проверка ролей: админ ли пользователь в конкретном чате."""

from __future__ import annotations

from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError

ADMIN_STATUSES = frozenset(
    {
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }
)


async def is_chat_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    """True, если пользователь админ или владелец чата.

    В личных чатах ролей нет: команды там и так доступны только владельцу
    диалога, поэтому вызывающая сторона решает это отдельно.
    """
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError:
        return False
    return member.status in ADMIN_STATUSES
