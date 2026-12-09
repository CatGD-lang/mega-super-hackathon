"""Права на команды: админ ли пользователь и какой у него уровень доступа."""

from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from app.commands import Access, CommandSpec, Scope
from app.texts import ru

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


async def resolve_access(bot: Bot, message: Message) -> Access:
    """Уровень автора сообщения — единая точка определения прав на команды.

    Сейчас уровень берётся только из Telegram: в личке пользователь хозяин
    диалога (ADMIN); в группе ADMIN — админ или владелец чата, а также
    анонимный админ (пишет от имени самой группы); остальные — ALL.
    Фаза 4: роли сотрудников из БД (AUDITOR, MODERATOR) добавляются здесь,
    после проверки Telegram-админов.
    """
    chat = message.chat
    if chat.type == "private":
        return Access.ADMIN
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and sender_chat.id == chat.id:
        return Access.ADMIN
    user = message.from_user
    if user is None:
        return Access.ALL
    if await is_chat_admin(bot, chat.id, user.id):
        return Access.ADMIN
    return Access.ALL


def denial_text(spec: CommandSpec, access: Access, chat_type: str) -> str | None:
    """Почему команда недоступна; None — можно выполнять."""
    if access < spec.access:
        return ru.ADMIN_ONLY
    if spec.scope is Scope.GROUP and chat_type == "private":
        return ru.GROUP_ONLY
    if spec.scope is Scope.PRIVATE and chat_type != "private":
        return ru.PRIVATE_ONLY
    return None


async def ensure_allowed(
    message: Message,
    bot: Any,
    spec: CommandSpec,
    access: Access | None = None,
) -> bool:
    """Проверка внутри хендлера для прямых вызовов (тесты, переиспользование).

    Через диспетчер права уже проверил шлюз и передал ``access``, поэтому
    повторного запроса к Telegram нет.
    """
    if access is None:
        access = await resolve_access(bot, message)
    denial = denial_text(spec, access, message.chat.type)
    if denial is None:
        return True
    await message.answer(denial)
    return False
