"""Очередь ручной проверки.

В режиме ``review`` бот не наказывает сам: он записывает событие и кладёт
его в очередь, чтобы админ принял решение по ``event_id``. Решение живёт
``ttl`` секунд — устаревшие записи автоматически выпадают, чтобы очередь
не росла бесконечно.

Модуль не зависит от Telegram и БД: время инъектируется.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

DEFAULT_REVIEW_TTL = 24 * 3600  # сутки


@dataclass(frozen=True, slots=True)
class ReviewItem:
    """Одно сообщение, ожидающее решения админа."""

    event_id: int
    chat_id: int
    message_id: int | None = None
    user_id: int | None = None
    score: int = 0
    created_at: float = 0.0


@dataclass(slots=True)
class ReviewQueue:
    """Очередь с TTL на решение."""

    ttl: float = DEFAULT_REVIEW_TTL
    clock: Callable[[], float] = time.time
    _items: dict[int, ReviewItem] = field(default_factory=dict)

    def add(
        self,
        event_id: int,
        *,
        chat_id: int,
        message_id: int | None = None,
        user_id: int | None = None,
        score: int = 0,
    ) -> ReviewItem:
        """Положить событие в очередь; повторный ``event_id`` заменяет запись."""
        item = ReviewItem(
            event_id=event_id,
            chat_id=chat_id,
            message_id=message_id,
            user_id=user_id,
            score=score,
            created_at=self.clock(),
        )
        self._items[event_id] = item
        return item

    def get(self, event_id: int) -> ReviewItem | None:
        """Вернуть актуальную запись или None, если её нет/истёк TTL."""
        self.purge_expired()
        return self._items.get(event_id)

    def pop(self, event_id: int) -> ReviewItem | None:
        """Забрать запись из очереди (после решения админа)."""
        self.purge_expired()
        return self._items.pop(event_id, None)

    def purge_expired(self, now: float | None = None) -> int:
        """Удалить записи старше ``ttl``, вернуть их количество."""
        if not self._items:
            return 0

        moment = self.clock() if now is None else now
        expired = [
            event_id
            for event_id, item in self._items.items()
            if moment - item.created_at >= self.ttl
        ]
        for event_id in expired:
            del self._items[event_id]
        return len(expired)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)
