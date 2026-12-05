"""Троттлинг уведомлений.

Чтобы админы не получали одно и то же уведомление на каждое сообщение
флудера, уведомления можно притормаживать по ключу (чат, автор).
Наказания при этом не отключаются — ограничивается только текст.

Модуль не знает про Telegram: время инъектируется.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field


@dataclass(slots=True)
class Cooldown:
    """Не чаще одного события на ключ за ``interval`` секунд."""

    interval: float
    clock: Callable[[], float] = time.monotonic
    _last: dict[Hashable, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.interval < 0:
            raise ValueError("interval не может быть отрицательным")

    def allow(self, key: Hashable) -> bool:
        """True, если событие можно пропустить; иначе False."""
        if self.interval <= 0:
            return True

        now = self.clock()
        self.purge(now)
        last = self._last.get(key)
        if last is not None and now - last < self.interval:
            return False

        self._last[key] = now
        return True

    def purge(self, now: float | None = None) -> int:
        """Удалить устаревшие ключи, вернуть их количество."""
        if not self._last:
            return 0

        moment = self.clock() if now is None else now
        expired = [key for key, at in self._last.items() if moment - at >= self.interval]
        for key in expired:
            del self._last[key]
        return len(expired)

    def clear(self) -> None:
        self._last.clear()

    def __len__(self) -> int:
        return len(self._last)
