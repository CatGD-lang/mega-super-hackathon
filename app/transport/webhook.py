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
import time
from collections.abc import Callable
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


def verify_secret(header_value: str | None, expected: str | None) -> bool:
    """Сверить заголовок с ожидаемым секретом за постоянное время.

    ``expected is None`` — dev-режим: проверка отключена, но пишем warning,
    чтобы забытый секрет не проскочил в прод незамеченным.
    """
    if expected is None:
        logger.warning("webhook secret не задан — проверка отключена (dev-режим)")
        return True
    if header_value is None:
        return False
    return hmac.compare_digest(header_value.encode("utf-8"), expected.encode("utf-8"))


class WebhookReceiver:
    """Обработчик одного webhook-запроса: секрет -> парсинг -> дедуп -> шард."""

    def __init__(
        self,
        shards: ShardRouter,
        dedup: DedupStore,
        secret: str | None = None,
        *,
        dedup_ttl: float = DEFAULT_DEDUP_TTL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.shards = shards
        self.dedup = dedup
        self.secret = secret
        self.dedup_ttl = dedup_ttl
        self.clock = clock

    async def handle(
        self,
        bot_id: int,
        payload: dict[str, Any],
        secret_header: str | None,
    ) -> HandleResult:
        """Обработать входящий апдейт и вернуть результат маршрутизации."""
        if not verify_secret(secret_header, self.secret):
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
            # Очередь переполнена: откатываем отметку, чтобы повтор не потерялся.
            unmark = getattr(self.dedup, "unmark", None)
            if unmark is not None:
                await unmark(bot_id, envelope.update_id)
            logger.warning(
                "очередь шарда %s переполнена, апдейт %s отклонён", shard, envelope.update_id
            )
            return HandleResult(REJECTED, shard)

        return HandleResult(ACCEPTED, shard)
