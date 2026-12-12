"""Приём и разбор Telegram-апдейтов, пришедших через webhook.

Модуль намеренно не зависит от aiogram ``Dispatcher``: слой транспорта только
проверяет секрет, разбирает конверт, отсекает повторы и раскладывает апдейт по
шарду. Что делать с апдейтом — решает обработчик шарда.

Порядок обработки одного запроса:

1. проверка секрета (``verify_secret``);
2. парсинг в ``UpdateEnvelope`` (``parse_update``);
3. дедупликация по ``(bot_id, update_id)``;
4. постановка в очередь шарда (``ShardRouter.submit``).
"""

from __future__ import annotations

import hmac
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.transport.dedup import DedupStore

if TYPE_CHECKING:
    from app.transport.shards import ShardRouter

logger = logging.getLogger(__name__)

# Допустимые статусы результата обработки.
ACCEPTED = "accepted"
DUPLICATE = "duplicate"
UNAUTHORIZED = "unauthorized"
INVALID = "invalid"
# Очередь шарда переполнена (backpressure): апдейт не принят, стоит повторить.
REJECTED = "rejected"

# Секрет помним час: повторная доставка приходит за секунды, а память не растёт.
DEFAULT_DEDUP_TTL = 3600.0

# Переполнение очереди — штатный сигнал backpressure, но под массовой
# перегрузкой WARNING на каждый 503 заливает лог: пишем первый отказ как есть,
# дальше — каждый ``REJECT_LOG_EVERY``-й с накопленным счётчиком.
REJECT_LOG_EVERY = 100

# Типы апдейтов, где ``chat`` лежит прямо в объекте апдейта.
_CHAT_CONTAINERS = (
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
    "my_chat_member",
    "chat_member",
    "chat_join_request",
)


@dataclass(frozen=True, slots=True)
class UpdateEnvelope:
    """Нормализованный Telegram-апдейт для маршрутизации."""

    bot_id: int
    update_id: int
    chat_id: int | None
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class HandleResult:
    """Итог обработки webhook-запроса.

    ``status`` — один из ``accepted``/``duplicate``/``unauthorized``/``invalid``
    (или ``rejected`` при переполнении очереди шарда). ``shard`` заполнен, когда
    апдейт удалось привязать к шарду.
    """

    status: str
    shard: int | None = None


def _extract_chat_id(payload: dict[str, Any]) -> int | None:
    """Достать ``chat_id`` из любого известного типа апдейта, иначе ``None``."""
    for key in _CHAT_CONTAINERS:
        node = payload.get(key)
        if isinstance(node, dict):
            chat = node.get("chat")
            if isinstance(chat, dict):
                chat_id = chat.get("id")
                if isinstance(chat_id, int) and not isinstance(chat_id, bool):
                    return chat_id

    callback = payload.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        if isinstance(message, dict):
            chat = message.get("chat")
            if isinstance(chat, dict):
                chat_id = chat.get("id")
                if isinstance(chat_id, int) and not isinstance(chat_id, bool):
                    return chat_id
    return None


def parse_update(bot_id: int, payload: dict[str, Any]) -> UpdateEnvelope:
    """Собрать ``UpdateEnvelope`` из сырого апдейта.

    ``update_id`` обязателен и целочислен — без него невозможна идемпотентность,
    поэтому ``ValueError`` уходит наверх (в ``invalid``). ``chat_id`` достаётся
    «мягко»: у служебных апдейтов (``inline_query`` и т.п.) его может не быть.
    """
    if not isinstance(payload, dict):
        raise ValueError("апдейт должен быть объектом")

    raw_update_id = payload.get("update_id")
    if isinstance(raw_update_id, bool) or not isinstance(raw_update_id, int):
        raise ValueError(f"некорректный update_id: {raw_update_id!r}")

    return UpdateEnvelope(
        bot_id=bot_id,
        update_id=raw_update_id,
        chat_id=_extract_chat_id(payload),
        payload=payload,
    )


def env_is_prod(env: Mapping[str, str] | None = None) -> bool:
    """Запущены ли мы в проде (``SHIELD_ENV=prod|production``)."""
    source = os.environ if env is None else env
    raw = (source.get("SHIELD_ENV") or "").strip().lower()
    return raw in {"prod", "production"}


# Предупреждение «секрет не задан» пишем один раз на процесс, а не на каждый
# апдейт: иначе лог превращается в шум при тысячах запросов в секунду.
_warned_no_secret = False


def verify_secret(
    header_value: str | None,
    expected: str | None,
    *,
    require: bool = False,
    warn: bool = True,
) -> bool:
    """Сверить заголовок с ожидаемым секретом за постоянное время.

    ``expected is None`` — dev-режим: проверка отключена, но пишем warning
    (один раз на процесс; ``warn=False`` — вызывающий уже предупредил).
    С ``require=True`` (прод) отсутствие секрета — ошибка конфигурации, и
    такой webhook отклоняется: fail-closed, а не «принимаем всех, раз забыли».
    """
    global _warned_no_secret
    if expected is None:
        if require:
            if not _warned_no_secret:
                _warned_no_secret = True
                logger.error("SHIELD_ENV=prod, но webhook secret не задан — запросы отклоняются")
            return False
        if warn and not _warned_no_secret:
            _warned_no_secret = True
            logger.warning("webhook secret не задан — проверка отключена (dev-режим)")
        return True
    if header_value is None:
        return False
    return hmac.compare_digest(header_value.encode("utf-8"), expected.encode("utf-8"))


class WebhookReceiver:
    """Обработчик одного webhook-запроса: секрет -> парсинг -> дедуп -> шард."""

    # Счётчики отказов для сэмплирования WARNING. Объявлены полями класса с
    # дефолтами, чтобы не менять конструктор: первый отказ логируется сразу,
    # дальше — раз в ``REJECT_LOG_EVERY``; ``_rejected_logged`` хранит значение
    # счётчика на момент прошлого лога (для «и ещё M отклонённых»).
    _rejected = 0
    _rejected_logged = 0

    def __init__(
        self,
        shards: ShardRouter,
        dedup: DedupStore,
        secret: str | None = None,
        *,
        dedup_ttl: float = DEFAULT_DEDUP_TTL,
        clock: Callable[[], float] = time.time,
        require_secret: bool | None = None,
    ) -> None:
        # Откат отметки обязателен: без ``unmark`` отклонённый перегрузкой
        # апдейт навсегда остаётся «дубликатом» и теряется. Лучше упасть на
        # старте, чем молча терять сообщения.
        if not isinstance(dedup, DedupStore):
            raise TypeError("dedup должен реализовать DedupStore (check_and_mark + unmark)")
        self.shards = shards
        self.dedup = dedup
        self.secret = secret
        self.dedup_ttl = dedup_ttl
        self.clock = clock
        # None — решаем по окружению: в проде отсутствие секрета запрещено.
        self.require_secret = env_is_prod() if require_secret is None else require_secret
        if secret is None:
            # Один warning на сборку сервиса, а не на каждый из тысяч апдейтов.
            if self.require_secret:
                logger.error("SHIELD_ENV=prod, но webhook secret не задан — запросы отклоняются")
            else:
                logger.warning("webhook secret не задан — проверка отключена (dev-режим)")

    async def handle(
        self,
        bot_id: int,
        payload: dict[str, Any],
        secret_header: str | None,
    ) -> HandleResult:
        """Обработать входящий апдейт и вернуть результат маршрутизации."""
        if not verify_secret(secret_header, self.secret, require=self.require_secret, warn=False):
            return HandleResult(UNAUTHORIZED)

        try:
            envelope = parse_update(bot_id, payload)
        except ValueError as exc:
            logger.info("пропущен некорректный апдейт: %s", exc)
            return HandleResult(INVALID)

        is_new = await self.dedup.check_and_mark(
            bot_id,
            envelope.update_id,
            ttl=self.dedup_ttl,
            now=self.clock(),
        )
        if not is_new:
            return HandleResult(DUPLICATE)

        shard = self.shards.shard_index(envelope)
        if not await self.shards.submit(envelope):
            # Очередь переполнена: откатываем отметку, чтобы повтор не потерялся
            # (протокол ``DedupStore`` гарантирует ``unmark``).
            await self.dedup.unmark(bot_id, envelope.update_id)
            self._log_rejected(shard, envelope.update_id)
            return HandleResult(REJECTED, shard)

        return HandleResult(ACCEPTED, shard)

    def _log_rejected(self, shard: int, update_id: int) -> None:
        """WARNING про переполнение очереди с сэмплированием.

        На массовой перегрузке отказов тысячи в секунду, и строка на каждый —
        это мегабайты лога, в которых не видно ничего. Пишем первый отказ как
        раньше (совместимо с прежним поведением), затем каждый
        ``REJECT_LOG_EVERY``-й — с итогом «и ещё M отклонённых» с прошлого лога.
        Счётчики — поля экземпляра, поэтому несколько ``WebhookReceiver`` в
        одном процессе не мешают друг другу.
        """
        self._rejected += 1
        if self._rejected == 1:
            logger.warning("очередь шарда %s переполнена, апдейт %s отклонён", shard, update_id)
            self._rejected_logged = 1
            return
        if self._rejected % REJECT_LOG_EVERY:
            return
        logger.warning(
            "очередь шарда %s переполнена, апдейт %s отклонён: всего %s отказов, "
            "и ещё %s отклонённых с прошлого предупреждения",
            shard,
            update_id,
            self._rejected,
            self._rejected - self._rejected_logged,
        )
        self._rejected_logged = self._rejected
