"""Проверка прав бота в чатах при старте.

Polling не должен падать, если бота удалили из чата или не выдали права:
проблема логируется, а `/diag` показывает её администратору. Сетевые
ошибки Telegram по одному чату не мешают проверить остальные.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.db.repositories import Repositories
from app.texts import ru

logger = logging.getLogger(__name__)

_ADMIN_VALUES = frozenset({"administrator", "creator"})


@dataclass(frozen=True, slots=True)
class ChatRights:
    """Права бота в одном чате."""

    chat_id: int
    status: str
    can_delete: bool
    can_restrict: bool
    can_manage: bool = False

    @property
    def ok(self) -> bool:
        return self.status in _ADMIN_VALUES and self.can_delete and self.can_restrict

    @property
    def missing(self) -> list[str]:
        """Названия недостающих прав (для логов и диагностики)."""
        result = []
        if not self.can_delete:
            result.append(ru.RIGHT_DELETE)
        if not self.can_restrict:
            result.append(ru.RIGHT_RESTRICT)
        if not self.can_manage:
            result.append(ru.RIGHT_MANAGE)
        return result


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
        can_manage=owner or bool(getattr(member, "can_manage_chat", False)),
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


async def check_allowed_chats_rights(bot: Bot, chat_ids: Iterable[int]) -> list[ChatRights]:
    """Проверить права бота в каждом чате из ALLOWED_CHAT_IDS.

    Возвращает чаты, где не хватает прав или статус неизвестен. Ошибки Telegram
    по одному чату логируются и не мешают проверке остальных.
    """
    problems: list[ChatRights] = []
    for chat_id in chat_ids:
        rights = await check_chat_rights(bot, chat_id)
        if rights is None:
            problems.append(ChatRights(chat_id, "unknown", False, False))
            continue
        missing = rights.missing
        if rights.status not in _ADMIN_VALUES or missing:
            problems.append(rights)
            logger.warning(
                ru.RIGHTS_CHAT_MISSING,
                chat_id,
                ", ".join(missing) or "-",
                rights.status,
            )
        else:
            logger.info(ru.RIGHTS_CHAT_OK, chat_id)
    return problems


async def check_privacy_mode(bot: Bot) -> bool | None:
    """True, если privacy mode включён (бот не читает все сообщения группы).

    None — не удалось узнать. Предупреждение пишется в лог.
    """
    try:
        me = await bot.get_me()
    except TelegramAPIError as exc:
        logger.warning(ru.RIGHTS_PRIVACY_FAIL, exc)
        return None
    enabled = not bool(getattr(me, "can_read_all_group_messages", False))
    if enabled:
        logger.warning(ru.RIGHTS_PRIVACY_ON)
    return enabled


async def run_startup_rights_check(bot: Bot, chat_ids: Iterable[int]) -> list[ChatRights]:
    """Безопасная проверка при старте: никакие ошибки не выходят наружу."""
    ids = tuple(chat_ids)
    problems: list[ChatRights] = []
    try:
        if ids:
            problems = await check_allowed_chats_rights(bot, ids)
        else:
            logger.info(ru.RIGHTS_NO_CHATS)
        await check_privacy_mode(bot)
    except Exception:
        logger.exception("проверка прав бота не удалась, продолжаю запуск")
    return problems
