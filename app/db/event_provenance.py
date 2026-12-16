"""Происхождение событий: доверенный bot ID и точная цель удаления.

Общий DTO ``Event`` не меняется. В PostgreSQL ``created_at`` входит в ключ
партиционирования; SQLite VK дополнительно требует совпадения текущего чата
и снимка организации. Исторический TG-вызов не запрашивает VK provenance.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class DeleteTarget:
    """Ровно то, что нужно site-delete: каким ботом, в каком чате что удалять."""

    event_id: int
    created_at: int
    org_id: int
    chat_id: int
    message_id: int
    bot_id: int
    platform: Literal["telegram", "vk"] = "telegram"
    native_peer_id: int | None = None


def positive_bot_id(value: object) -> int | None:
    """Нормализовать идентификатор бота: только положительный ``int``.

    ``bool`` — подкласс ``int``, но идентификатором бота быть не может;
    ``0`` и отрицательные значения отсекаются (миграция не ставит CHECK,
    поэтому позитивность проверяет приложение).
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def trusted_bot_id(bot: object | None) -> int | None:
    """``Bot.id`` доверенного объекта; ``None`` для ``None`` и битых значений."""
    if bot is None:
        return None
    try:
        value = getattr(bot, "id", None)
    except Exception:  # noqa: BLE001 - чужой объект не должен ронять хендлер
        return None
    return positive_bot_id(value)


def _accepts_bot_id(events: object) -> bool:
    """Принимает ли этот backend keyword ``bot_id``."""
    add = getattr(events, "add", None)
    if add is None:
        return False
    try:
        return "bot_id" in inspect.signature(add).parameters
    except (TypeError, ValueError):
        # Обёртка без читаемой сигнатуры: PG-фасет узнаём по delete_target.
        return callable(getattr(events, "delete_target", None))


async def record_event(
    events: Any,
    chat_id: int,
    *,
    bot_id: int | None = None,
    **fields: Any,
) -> int:
    """Записать событие, добавив ``bot_id`` только поддерживающему бэкенду."""
    normalized = positive_bot_id(bot_id)
    if normalized is not None and _accepts_bot_id(events):
        fields["bot_id"] = normalized
    return await events.add(chat_id, **fields)


async def read_delete_target(
    events: Any,
    *,
    created_at: int,
    event_id: int,
    org_id: int,
) -> DeleteTarget | None:
    """Прочитать TG-цель удаления; бэкенд без фасета возвращает ``None``."""
    reader = getattr(events, "delete_target", None)
    if reader is None:
        return None
    return await reader(created_at=created_at, event_id=event_id, org_id=org_id)


__all__ = [
    "DeleteTarget",
    "positive_bot_id",
    "read_delete_target",
    "record_event",
    "trusted_bot_id",
]
