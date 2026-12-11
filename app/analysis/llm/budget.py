"""Бюджет вызовов LLM: счётчики в памяти, сутки по UTC, инъекция `now`.

`admit` резервирует один вызов на текущие сутки и возвращает `False`, когда
лимит исчерпан. `charge` учитывает потраченные токены. При смене календарных
суток (UTC) счётчики сбрасываются. Всё под `asyncio.Lock`, чтобы параллельные
вызовы не выходили за лимит.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any


def _utc_day(now: float) -> str:
    """Календарные сутки UTC в виде `YYYY-MM-DD`."""
    return datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()


class Budget:
    """Суточный лимит вызовов и счётчик токенов."""

    def __init__(self, max_calls_per_day: int, max_tokens_per_call: int) -> None:
        self.max_calls_per_day = max(0, max_calls_per_day)
        self.max_tokens_per_call = max(0, max_tokens_per_call)
        self._calls = 0
        self._tokens = 0
        self._day: str | None = None
        self._lock = asyncio.Lock()

    def _roll_locked(self, now: float) -> None:
        """Сбросить счётчики, если наступили новые сутки. Вызывать под lock."""
        day = _utc_day(now)
        if self._day != day:
            self._day = day
            self._calls = 0
            self._tokens = 0

    async def admit(self, now: float) -> bool:
        """Разрешить вызов: `True` и +1 к счётчику, либо `False` при лимите."""
        async with self._lock:
            self._roll_locked(now)
            if self._calls >= self.max_calls_per_day:
                return False
            self._calls += 1
            return True

    async def charge(self, tokens: int, now: float) -> None:
        """Учесть потраченные токены."""
        async with self._lock:
            self._roll_locked(now)
            self._tokens += max(0, int(tokens))

    def snapshot(self, now: float) -> dict[str, Any]:
        """Текущее состояние: вызовы, токены и лимиты за сутки."""
        day = _utc_day(now)
        current_day = day == self._day
        return {
            "day": day,
            "calls": self._calls if current_day else 0,
            "tokens": self._tokens if current_day else 0,
            "max_calls_per_day": self.max_calls_per_day,
            "max_tokens_per_call": self.max_tokens_per_call,
        }
