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
DEFAULT_MAX_SIZE = 1000  # записей в очереди одновременно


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
    """Очередь с TTL на решение.

    ``max_size`` — предохранитель: если админы не разбирают очередь сутками,
    старые записи вытесняются, а не копятся в памяти.
    """

    ttl: float = DEFAULT_REVIEW_TTL
    clock: Callable[[], float] = time.time
    max_size: int = DEFAULT_MAX_SIZE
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
        # Чистим при добавлении, а не только при чтении: без решений админов
        # get/pop не вызываются и просроченные записи жили бы вечно.
        self.purge_expired()
        if self.max_size > 0 and len(self._items) >= self.max_size:
            self._drop_oldest(len(self._items) - self.max_size + 1)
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

    def _drop_oldest(self, count: int) -> None:
        """Вытеснить самые старые записи (FIFO по ``created_at``)."""
        if count <= 0 or not self._items:
            return
        oldest = sorted(self._items.values(), key=lambda item: item.created_at)[:count]
        for item in oldest:
            self._items.pop(item.event_id, None)

    def get(self, event_id: int) -> ReviewItem | None:
        """Вернуть актуальную запись или None, если её нет/истёк TTL."""
        item = self._items.get(event_id)
        if item is None:
            return None
        if self.clock() - item.created_at >= self.ttl:
            self._items.pop(event_id, None)
            return None
        return item

    def pop(self, event_id: int) -> ReviewItem | None:
        """Забрать запись из очереди (после решения админа)."""
        item = self.get(event_id)
        self._items.pop(event_id, None)
        return item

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
