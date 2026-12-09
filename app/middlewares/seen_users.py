"""Запоминает участников групп: нужно, чтобы находить человека по @нику.

Внешний middleware сообщений: видит каждое сообщение группы или
супергруппы, в том числе команды и служебные «вступил в чат», и в любом
случае пропускает его дальше. Ошибка БД здесь не должна ломать модерацию,
поэтому сбой только пишется в лог.

Чтобы не делать запись с коммитом на каждое сообщение, повторное касание
того же человека с теми же ником и именем пропускается в течение
``TOUCH_INTERVAL`` секунд.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import Message, TelegramObject, User

from app.db.repositories import Repositories

logger = logging.getLogger(__name__)

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
TOUCH_INTERVAL = 60.0
MAX_CACHE = 10_000


class SeenUsersMiddleware(BaseMiddleware):
    def __init__(
        self,
        *,
        interval: float = TOUCH_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        max_cache: int = MAX_CACHE,
    ) -> None:
        self.interval = interval
        self.clock = clock
        self.max_cache = max_cache
        # (чат, пользователь) -> (ник, имя, момент последней записи)
        self._cache: dict[tuple[int, int], tuple[str | None, str, float]] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        repos = data.get("repos")
        if isinstance(event, Message) and event.chat.type in GROUP_TYPES and repos is not None:
            await self._remember(repos, event)
        return await handler(event, data)

    async def _remember(self, repos: Repositories, message: Message) -> None:
        # Вступившие: служебное сообщение надёжнее chat_member, он требует прав админа.
        for user in message.new_chat_members or ():
            await self._touch(repos, message.chat.id, user, joined=True)
        user = message.from_user
        if user is not None:
            await self._touch(repos, message.chat.id, user)

    async def _touch(
        self, repos: Repositories, chat_id: int, user: User, *, joined: bool = False
    ) -> None:
        if user.is_bot:
            return
        key = (chat_id, user.id)
        now = self.clock()
        cached = self._cache.get(key)
        same = cached is not None and cached[:2] == (user.username, user.full_name)
        if not joined and same and now - cached[2] < self.interval:
            return
        try:
            await repos.seen_users.touch(
                chat_id,
                user.id,
                username=user.username,
                full_name=user.full_name,
                joined=joined,
            )
        except Exception:
            logger.exception("seen_users: не удалось записать %s в чате %s", user.id, chat_id)
            return
        if len(self._cache) >= self.max_cache:
            self._cache.clear()
        self._cache[key] = (user.username, user.full_name, now)
