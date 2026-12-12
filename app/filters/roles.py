"""Права на команды: админ ли пользователь и какой у него уровень доступа."""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from app.commands import Access, CommandSpec, Scope
from app.db.contract.errors import Unavailable
from app.services.staff import StaffStore, staff_access
from app.texts import ru

logger = logging.getLogger(__name__)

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


async def user_access(
    bot: Bot,
    chat_id: int,
    user_id: int,
    db: StaffStore | aiosqlite.Connection | None = None,
) -> Access:
    """Уровень пользователя в группе: админ Telegram, иначе роль из БД, иначе ALL.

    Для админов Telegram запроса к БД нет; для остальных — один запрос по
    первичному ключу ``staff``. Сбой БД не повышает права: уровень ALL.
    ``db`` может быть готовым фасетом или старым SQLite-соединением.
    """
    if await is_chat_admin(bot, chat_id, user_id):
        return Access.ADMIN
    try:
        return await staff_access(db, chat_id, user_id)
    except (aiosqlite.Error, Unavailable):
        logger.exception("не удалось прочитать роль сотрудника %s в чате %s", user_id, chat_id)
        return Access.ALL


async def resolve_access(
    bot: Bot,
    message: Message,
    db: StaffStore | aiosqlite.Connection | None = None,
) -> Access:
    """Уровень автора сообщения — единая точка определения прав на команды.

    В личке пользователь хозяин диалога (ADMIN). В группе ADMIN — админ или
    владелец чата, а также анонимный админ (пишет от имени самой группы).
    Остальным уровень дают роли сотрудников из таблицы ``staff``: moderator ->
    MODERATOR, auditor -> AUDITOR; без роли — ALL. Роль auditor никогда не
    даёт прав MODERATOR. ``db=None`` (прямой вызов без БД) — только Telegram.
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
    return await user_access(bot, chat.id, user.id, db)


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
    db: StaffStore | aiosqlite.Connection | None = None,
) -> bool:
    """Проверка внутри хендлера для прямых вызовов (тесты, переиспользование).

    Через диспетчер права уже проверил шлюз и передал ``access``, поэтому
    повторного запроса к Telegram и БД нет.
    """
    if access is None:
        access = await resolve_access(bot, message, db)
    denial = denial_text(spec, access, message.chat.type)
    if denial is None:
        return True
    try:
        await message.answer(denial)
    except TelegramAPIError as exc:
        # Отказ не должен превращаться в необработанную ошибку апдейта.
        logger.warning("отказ на /%s не доставлен: %s", spec.name, exc)
    return False
