"""Бюджет вызовов LLM: счётчики в памяти, сутки по UTC, инъекция `now`.

`admit` резервирует один вызов на текущие сутки и возвращает `False`, когда
лимит исчерпан. `charge` учитывает потраченные токены и деньги. При смене
календарных суток (UTC) счётчики сбрасываются. Всё под `asyncio.Lock`, чтобы
параллельные вызовы не выходили за лимит.

Денежный лимит (`AI_BUDGET_USD`) действует только вместе с ценой
(`AI_PRICE_PER_MTOK`, USD за миллион токенов): без цены посчитать стоимость
нельзя, и бюджет «в долларах» молча не ограничивал бы ничего. Роутер в этом
случае пишет предупреждение при старте, а `Budget.snapshot()` показывает
`money_enforced=False`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any


def _utc_day(now: float) -> str:
    """Календарные сутки UTC в виде `YYYY-MM-DD`."""
    return datetime.fromtimestamp(now, tz=timezone.utc).date().isoformat()


class Budget:
    """Суточный лимит вызовов, счётчик токенов и денежный потолок."""

    def __init__(
        self,
        max_calls_per_day: int,
        max_tokens_per_call: int,
        *,
        budget_usd: float = 0.0,
        price_per_mtok: float = 0.0,
    ) -> None:
        self.max_calls_per_day = max(0, max_calls_per_day)
        self.max_tokens_per_call = max(0, max_tokens_per_call)
        self.budget_usd = max(0.0, float(budget_usd))
        self.price_per_mtok = max(0.0, float(price_per_mtok))
        self._calls = 0
        self._tokens = 0
        self._spent_usd = 0.0
        self._day: str | None = None
        self._lock = asyncio.Lock()

    @property
    def money_enforced(self) -> bool:
        """Денежный лимит реально работает (заданы и сумма, и цена)."""
        return self.budget_usd > 0.0 and self.price_per_mtok > 0.0

    def cost_for(self, tokens: int) -> float:
        """Стоимость порции токенов в долларах по настроенной цене."""
        if self.price_per_mtok <= 0.0:
            return 0.0
        return max(0, int(tokens)) * self.price_per_mtok / 1_000_000.0

    def _roll_locked(self, now: float) -> None:
        """Сбросить счётчики, если наступили новые сутки. Вызывать под lock."""
        day = _utc_day(now)
        if self._day != day:
            self._day = day
            self._calls = 0
            self._tokens = 0
            self._spent_usd = 0.0

    async def admit(self, now: float) -> bool:
        """Разрешить вызов: `True` и +1 к счётчику, либо `False` при лимите."""
        async with self._lock:
            self._roll_locked(now)
            if self._calls >= self.max_calls_per_day:
                return False
            if self.money_enforced and self._spent_usd >= self.budget_usd:
                return False
            self._calls += 1
            return True

    async def charge(self, tokens: int, now: float) -> None:
        """Учесть потраченные токены и их стоимость."""
        async with self._lock:
            self._roll_locked(now)
            tokens = max(0, int(tokens))
            self._tokens += tokens
            self._spent_usd += self.cost_for(tokens)

    def snapshot(self, now: float) -> dict[str, Any]:
        """Текущее состояние: вызовы, токены, деньги и лимиты за сутки."""
        day = _utc_day(now)
        current_day = day == self._day
        return {
            "day": day,
            "calls": self._calls if current_day else 0,
            "tokens": self._tokens if current_day else 0,
            "max_calls_per_day": self.max_calls_per_day,
            "max_tokens_per_call": self.max_tokens_per_call,
            "spent_usd": round(self._spent_usd if current_day else 0.0, 6),
            "budget_usd": self.budget_usd,
            "price_per_mtok": self.price_per_mtok,
            "money_enforced": self.money_enforced,
        }
