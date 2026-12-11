"""Антифлуд для команд и защита от петель.

Сообщения обычных участников не троттлятся: каждое из них должно пройти
модерацию, иначе флуд спокойно обойдёт фильтр. Ограничиваются только
ответы бота на команды, чтобы один пользователь не завалил чат ответами
и не упёрся в лимиты Telegram.

Поэтому окно проверяет шлюз команд (``app.middlewares.command_gate``)
через ``allow()`` и только для уже распознанной команды. Внешним
middleware роутера троттлинг ставить нельзя: он видит все сообщения, и
его ``None`` останавливает распространение апдейта до модерации.

Ключ — пара ``(chat_id, user_id)``, время — монотонные часы. Модуль
работает с любым событием, у которого есть чат и автор (Message,
CallbackQuery), поэтому его легко тестировать без Telegram.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import TelegramObject

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL = 1.0
DEFAULT_MAX_KEYS = 10_000


class ThrottleMiddleware(BaseMiddleware):
    """Пропускать не больше одного события на пару (чат, автор) за interval."""

    def __init__(
        self,
        interval: float = DEFAULT_INTERVAL,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = DEFAULT_MAX_KEYS,
    ) -> None:
        if interval < 0:
            raise ValueError("interval не может быть отрицательным")
        if max_keys <= 0:
            raise ValueError("max_keys должен быть положительным")
        self.interval = interval
        self.clock = clock
        self.max_keys = max_keys
        self._last: dict[tuple[int | None, int | None], float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not self.allow(event):
            return None
        return await handler(event, data)

    def allow(self, event: TelegramObject) -> bool:
        """Отметить событие; False, если окно для этой пары ещё не прошло."""
        key = event_key(event)
        if key is None or self.interval == 0:
            return True

        now = self.clock()
        last = self._last.get(key)
        if last is not None and now - last < self.interval:
            logger.debug("троттлинг %s: прошло %.2f с", key, now - last)
            return False

        self._last[key] = now
        self._prune(now)
        return True

    def _prune(self, now: float) -> None:
        """Не дать словарю расти бесконечно на больших чатах."""
        if len(self._last) <= self.max_keys:
            return
        expired = [key for key, moment in self._last.items() if now - moment >= self.interval]
        for key in expired:
            del self._last[key]


def event_key(event: TelegramObject) -> tuple[int | None, int | None, str | None] | None:
    """Ключ ``(chat_id, user_id, callback_data)`` для сообщения или callback-а.

    Для callback-ов в ключ входит ``data``: повторное нажатие той же кнопки
    гасится, а разные кнопки (решения по разным событиям) не мешают друг другу.
    """
    user = getattr(event, "from_user", None)
    chat = getattr(event, "chat", None)
    if chat is None:
        # У CallbackQuery чат лежит внутри message.
        message = getattr(event, "message", None)
        chat = getattr(message, "chat", None)

    chat_id = getattr(chat, "id", None)
    user_id = getattr(user, "id", None)
    if chat_id is None and user_id is None:
        return None
    data = getattr(event, "data", None)
    return chat_id, user_id, None if data is None else str(data)


class CallbackThrottleMiddleware(ThrottleMiddleware):
    """Троттлинг инлайн-кнопок: повторное нажатие гасим пустым ответом.

    Без ответа на callback у админа «крутится» кнопка и кажется, что бот
    завис, поэтому отброшенное нажатие подтверждаем без текста.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if self.allow(event):
            return await handler(event, data)
        answer = getattr(event, "answer", None)
        if answer is not None:
            try:
                await answer()
            except TelegramAPIError:
                logger.debug("callback уже неактуален")
        return None
