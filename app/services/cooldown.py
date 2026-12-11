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
    # Чистка раз в purge_interval секунд, а не на каждое событие: скан
    # словаря на каждый вызов — O(n), а просроченные ключи и так не
    # считаются активными.
    purge_interval: float = 60.0
    _last: dict[Hashable, float] = field(default_factory=dict)
    _last_purge: float = 0.0

    def __post_init__(self) -> None:
        if self.interval < 0:
            raise ValueError("interval не может быть отрицательным")

    def allow(self, key: Hashable) -> bool:
        """True, если событие можно пропустить; иначе False."""
        if self.interval <= 0:
            return True

        now = self.clock()
        self._maybe_purge(now)
        last = self._last.get(key)
        if last is not None and now - last < self.interval:
            return False

        self._last[key] = now
        return True

    def _maybe_purge(self, now: float) -> None:
        if now - self._last_purge < self.purge_interval:
            return
        self._last_purge = now
        self.purge(now)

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
