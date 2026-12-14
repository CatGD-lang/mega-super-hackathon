"""Индекс ролей участников Telegram: владелец/админ чата.

Модуль отвечает на один вопрос: **является ли автор сообщения реальным
администратором или владельцем этого чата**. Ответ влияет только на
модерацию: сообщения реальных админов/владельцев не проверяются фильтрами,
не получают варны, не пишут событий и не наказываются. Лента демо-сайта
захватывает их сообщения отдельно и раньше, поэтому не страдает.

Границы ответственности:

* это **не** роли сотрудников (``app.services.staff``, таблица ``staff``) и
  **не** роли организации (``portal_roles``). Совпадение уровня доступа не
  означает, что человек админ чата в Telegram, и наоборот;
* источник истины — Telegram. Индекс лишь кеширует последний ответ
  (``chat_roles``): свежие записи читаются без запроса к API, устаревшие
  перепроверяются, а событие ``chat_member`` обновляет запись сразу;
* ошибка Telegram API **не** повышает права: неизвестный статус считается
  «не админ», и обычная модерация продолжается (fail-closed). Такой ответ
  запоминается на короткую паузу (``ERROR_COOLDOWN``), чтобы сбой API не
  превращался в запрос на каждое сообщение, а после паузы статус
  перепроверяется.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Protocol

from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from app.db.repositories import ChatRole

logger = logging.getLogger(__name__)

#: Статусы Telegram, которые дают права владельца/администратора чата.
ADMIN_STATUSES = frozenset(
    {
        ChatMemberStatus.CREATOR,
        ChatMemberStatus.ADMINISTRATOR,
    }
)

#: Сколько секунд кеш считается свежим. Событие ``chat_member`` обновляет
#: запись раньше, TTL — страховка на пропущенные/недоставленные события.
DEFAULT_TTL = 300

#: Пауза после ошибки API: «не знаю» запоминается как «не админ» ненадолго,
#: чтобы сбой Telegram не превращался в запрос на каждое сообщение. Права
#: такой ответ не даёт, а после паузы статус перепроверяется.
ERROR_COOLDOWN = 60


def is_admin_status(status: object) -> bool:
    """True только для ``creator``/``administrator``; всё остальное — нет."""
    return status in ADMIN_STATUSES


class ChatRoleSource(Protocol):
    """Узкая часть репозитория, нужная индексу (удобно подменять в тестах)."""

    async def get(self, chat_id: int, user_id: int) -> ChatRole | None: ...

    async def set(
        self,
        chat_id: int,
        user_id: int,
        status: str,
        *,
        is_admin: bool,
        now: int | None = None,
    ) -> None: ...

    async def invalidate(self, chat_id: int, user_id: int) -> bool: ...


class ChatRoleIndex:
    """Кеш ролей участников с TTL и fail-closed ответом при сбое Telegram."""

    def __init__(
        self,
        roles: ChatRoleSource,
        *,
        ttl: int = DEFAULT_TTL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.roles = roles
        self.ttl = max(0, int(ttl))
        self.clock = clock

    async def is_admin(self, bot: Bot | None, chat_id: int, user_id: int) -> bool:
        """Админ ли пользователь; ``False`` при любом сомнении.

        ``bot is None`` — проверить нечем (прямой вызов в тестах), значит не
        админ: модерация продолжается как для обычного участника.
        """
        fresh = await self._cached(chat_id, user_id)
        if fresh is not None:
            return fresh
        if bot is None:
            return False
        return await self.refresh(bot, chat_id, user_id)

    async def refresh(self, bot: Bot, chat_id: int, user_id: int) -> bool:
        """Спросить Telegram и записать ответ; ошибка API — ``False``.

        Ошибочный ответ не даёт прав: он записывается как «не админ» со
        сроком годности ``ERROR_COOLDOWN``, чтобы не дёргать Telegram на
        каждое сообщение во время сбоя. После паузы статус перепроверяется.
        """
        try:
            member = await bot.get_chat_member(chat_id, user_id)
        except TelegramAPIError as exc:
            # Fail-closed: «не знаю» не даёт иммунитета от модерации.
            logger.warning(
                "chat_roles: не удалось узнать роль %s в чате %s: %s",
                user_id,
                chat_id,
                exc,
            )
            await self._remember_unknown(chat_id, user_id)
            return False
        status = str(getattr(member, "status", ""))
        admin = is_admin_status(status)
        try:
            await self.roles.set(chat_id, user_id, status, is_admin=admin, now=int(self.clock()))
        except Exception:  # noqa: BLE001 - кеш не должен ломать модерацию
            logger.exception("chat_roles: не удалось сохранить роль %s в чате %s", user_id, chat_id)
        return admin

    async def _remember_unknown(self, chat_id: int, user_id: int) -> None:
        """Отметить «не знаю» на короткий срок, не выдавая админских прав."""
        stale_after = min(ERROR_COOLDOWN, self.ttl)
        try:
            await self.roles.set(
                chat_id,
                user_id,
                "unknown",
                is_admin=False,
                now=int(self.clock()) - (self.ttl - stale_after),
            )
        except Exception:  # noqa: BLE001 - пауза после сбоя не критична
            logger.exception("chat_roles: не удалось записать паузу %s в чате %s", user_id, chat_id)

    async def record_status(self, chat_id: int, user_id: int, status: object) -> None:
        """Обновить запись из события ``chat_member`` (повышение/понижение)."""
        value = str(status)
        try:
            await self.roles.set(
                chat_id,
                user_id,
                value,
                is_admin=is_admin_status(value),
                now=int(self.clock()),
            )
        except Exception:  # noqa: BLE001 - событие не должно падать из-за кеша
            logger.exception("chat_roles: не удалось обновить роль %s в чате %s", user_id, chat_id)

    async def forget(self, chat_id: int, user_id: int) -> None:
        """Сбросить запись (участник вышел): следующая проверка — из Telegram."""
        try:
            await self.roles.invalidate(chat_id, user_id)
        except Exception:  # noqa: BLE001
            logger.exception("chat_roles: не удалось сбросить роль %s в чате %s", user_id, chat_id)

    async def _cached(self, chat_id: int, user_id: int) -> bool | None:
        """Свежая запись — её ответ; устаревшая/отсутствующая — ``None``."""
        try:
            row = await self.roles.get(chat_id, user_id)
        except Exception:  # noqa: BLE001 - битый кеш не должен ломать модерацию
            logger.exception("chat_roles: не удалось прочитать роль %s в чате %s", user_id, chat_id)
            return None
        if row is None or int(self.clock()) - row.checked_at > self.ttl:
            return None
        return row.is_admin


async def sender_is_chat_admin(
    bot: Bot | None,
    message: Message,
    roles: ChatRoleSource | None,
    *,
    clock: Callable[[], float] = time.time,
) -> bool:
    """Реальный ли автор сообщения админ/владелец этого чата.

    Анонимный админ (сообщение от имени самой группы) определяется по
    ``sender_chat``: это поле строит Telegram, подделать его в апдейте нельзя.
    Для всех остальных статус берётся из индекса. Нет индекса/бота — ``False``:
    модерация продолжается, а не пропускает сообщение.
    """
    chat = message.chat
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and sender_chat.id == chat.id:
        return True
    user = message.from_user
    if user is None or roles is None:
        return False
    index = ChatRoleIndex(roles, clock=clock)
    return await index.is_admin(bot, chat.id, user.id)


__all__ = [
    "ADMIN_STATUSES",
    "ChatRoleIndex",
    "ChatRoleSource",
    "DEFAULT_TTL",
    "is_admin_status",
    "sender_is_chat_admin",
]
