"""Шлюз команд реестра: антифлуд, уровень автора, права и передача в модерацию.

Это inner-middleware роутера команд: он работает только для сообщений,
которые уже совпали с командой из реестра. Обычный текст и неизвестные
команды (``.реклама t.me/...``) сюда не попадают и без задержек уходят
в модерацию.

Правило шлюза: командный слой не должен становиться обходом фильтра.
Всё, что прислал обычный участник (уровень ALL), после шлюза уходит в
модерацию как обычный текст: ``SkipHandler`` возвращает сообщение
диспетчеру, и тот передаёт его следующим роутерам. Так происходит:

- если сработал антифлуд — без ответа бота;
- если команда участнику не разрешена — после короткого отказа;
- после выполнения разрешённой команды: в ``/help t.me/...`` ссылка
  тоже должна пройти проверку.

Команды сотрудников и админов в модерацию не уходят, иначе
``/check <спам>`` удалил бы сам себя. Повтор их команды внутри окна
антифлуда тоже молча отбрасывается: уровень берётся из последнего
решения по этой паре (чат, автор), без запроса к Telegram.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.dispatcher.flags import get_flag
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, TelegramObject

from app.commands import SPEC_FLAG, Access, CommandSpec
from app.filters.roles import denial_text, resolve_access
from app.middlewares.throttle import ThrottleMiddleware, event_key
from app.services.staff import staff_for

logger = logging.getLogger(__name__)

AccessResolver = Callable[[Any, Message], Awaitable[Access]]


class CommandGate(BaseMiddleware):
    """Проверить команду из реестра перед хендлером и решить, кто её видит дальше."""

    def __init__(
        self,
        throttle: ThrottleMiddleware | None = None,
        *,
        resolver: AccessResolver | None = None,
    ) -> None:
        self.throttle = throttle if throttle is not None else ThrottleMiddleware()
        # Свой резолвер (тесты) получает (bot, message); штатный ещё и фасет staff.
        self.resolver = resolver if resolver is not None else resolve_access
        self._pass_staff = resolver is None
        # Последний уровень по паре (чат, автор): нужен только для повторов в окне.
        self._recent: dict[tuple[int | None, int | None], Access] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        spec: CommandSpec | None = get_flag(data, SPEC_FLAG)
        if spec is None or not isinstance(event, Message):
            return await handler(event, data)

        key = event_key(event)
        if not self.throttle.allow(event):
            if key is not None and self._recent.get(key, Access.ALL) > Access.ALL:
                return None
            raise SkipHandler

        if self._pass_staff:
            staff = staff_for(data.get("repos"), data.get("db"))
            access = await self.resolver(data["bot"], event, staff)  # type: ignore[call-arg]
        else:
            access = await self.resolver(data["bot"], event)
        self._remember(key, access)
        denial = denial_text(spec, access, event.chat.type)
        if denial is not None:
            logger.info("команда /%s отклонена: уровень %s", spec.name, access.name)
            # Отказ — это удобство, а не часть модерации: если Telegram не дал
            # ответить (флуд-лимит, бот заблокирован), сообщение участника всё
            # равно должно уйти дальше в модерацию, а не потеряться здесь.
            try:
                await event.answer(denial)
            except TelegramAPIError as exc:
                logger.warning("отказ на /%s не доставлен: %s", spec.name, exc)
            result = None
        else:
            data["access"] = access
            result = await handler(event, data)

        if access is Access.ALL:
            raise SkipHandler
        return result

    def _remember(self, key: tuple[int | None, int | None] | None, access: Access) -> None:
        if key is None:
            return
        self._recent.pop(key, None)
        self._recent[key] = access
        while len(self._recent) > self.throttle.max_keys:
            del self._recent[next(iter(self._recent))]
