"""Реализация кеша, лимитера и локов в памяти процесса.

Нужна как прозрачный fallback, когда Redis недоступен (локальная разработка,
демо, CI). Часы и ёмкость инъектируются, поэтому поведение тестируется без
сети и без реального времени.

Потокобезопасность «в рамках loop»: ни один публичный метод не делает
``await`` между чтением и записью состояния, поэтому гонок между задачами
одного event loop нет. Блокирующие пути лока используют ``asyncio.sleep``.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from app.cache.base import LockContext, caller_clock, validate_rate_args, validate_ttl

DEFAULT_CAPACITY = 1024
DEFAULT_MAX_KEYS = 10_000
LOCK_POLL = 0.05


@dataclass(frozen=True, slots=True)
class _Entry:
    """Значение кеша вместе с абсолютным временем истечения."""

    value: bytes
    expires_at: float | None


class MemoryCache:
    """LRU-кеш с TTL и ограничением ёмкости."""

    def __init__(
        self,
        capacity: int = DEFAULT_CAPACITY,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity должен быть положительным")
        self.capacity = capacity
        self.clock = clock
        self._data: OrderedDict[str, _Entry] = OrderedDict()
        self._closed = False

    def _alive(self, key: str, now: float) -> _Entry | None:
        """Вернуть живую запись, попутно удалив просроченную."""
        entry = self._data.get(key)
        if entry is None:
            return None
        if entry.expires_at is not None and entry.expires_at <= now:
            del self._data[key]
            return None
        return entry

    def _store(self, key: str, value: bytes, expires_at: float | None) -> None:
        if key in self._data:
            del self._data[key]
        elif len(self._data) >= self.capacity:
            # Самая старая по обращению запись — первая в OrderedDict.
            self._data.popitem(last=False)
        self._data[key] = _Entry(value, expires_at)

    async def get(self, key: str) -> bytes | None:
        entry = self._alive(key, self.clock())
        if entry is None:
            return None
        self._data.move_to_end(key)
        return entry.value

    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        now = self.clock()
        if ttl is not None and ttl <= 0:
            self._data.pop(key, None)
            return
        expires_at = None if ttl is None else now + ttl
        self._store(key, bytes(value), expires_at)

    async def delete(self, key: str) -> bool:
        now = self.clock()
        entry = self._data.get(key)
        if entry is None:
            return False
        del self._data[key]
        return entry.expires_at is None or entry.expires_at > now

    async def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int:
        now = self.clock()
        entry = self._alive(key, now)
        if entry is None:
            current = 0
            expires_at = None if ttl is None else now + ttl
            if ttl is not None and ttl <= 0:
                # Срок уже истёк — значение не сохраняем, но ответ честный.
                return amount
        else:
            try:
                current = int(entry.value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"значение ключа {key!r} не является числом") from exc
            expires_at = entry.expires_at
        result = current + amount
        self._store(key, str(result).encode(), expires_at)
        return result

    async def purge_expired(self, now: float | None = None) -> int:
        """Удалить все просроченные записи; вернуть их количество."""
        moment = self.clock() if now is None else now
        expired = [
            key
            for key, entry in self._data.items()
            if entry.expires_at is not None and entry.expires_at <= moment
        ]
        for key in expired:
            del self._data[key]
        return len(expired)

    async def ping(self) -> bool:
        return not self._closed

    async def close(self) -> None:
        self._data.clear()
        self._closed = True

    def __len__(self) -> int:
        return len(self._data)


class MemoryRateLimiter:
    """Скользящее окно на журнале меток времени каждого ключа."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = DEFAULT_MAX_KEYS,
    ) -> None:
        if max_keys <= 0:
            raise ValueError("max_keys должен быть положительным")
        self.clock = clock
        self.max_keys = max_keys
        self._events: dict[str, deque[float]] = {}

    @staticmethod
    def _trim(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _maybe_prune(self, now: float, window: float) -> None:
        if len(self._events) <= self.max_keys:
            return
        stale = [
            key for key, bucket in self._events.items() if not bucket or bucket[-1] <= now - window
        ]
        for key in stale:
            del self._events[key]

    async def allow(
        self,
        key: str,
        *,
        limit: int,
        window: float,
        cost: int = 1,
        now: float | None = None,
    ) -> bool:
        validate_rate_args(limit=limit, window=window, cost=cost)
        moment = caller_clock(now, self.clock)
        bucket = self._events.get(key)
        if bucket is None:
            bucket = deque()
            self._events[key] = bucket
        self._trim(bucket, moment - window)
        if len(bucket) + cost > limit:
            return False
        bucket.extend([moment] * cost)
        self._maybe_prune(moment, window)
        return True

    async def retry_after(
        self,
        key: str,
        *,
        limit: int,
        window: float,
        now: float | None = None,
    ) -> float:
        validate_rate_args(limit=limit, window=window)
        moment = caller_clock(now, self.clock)
        bucket = self._events.get(key)
        if not bucket:
            return 0.0
        self._trim(bucket, moment - window)
        if len(bucket) + 1 <= limit:
            return 0.0
        need = len(bucket) + 1 - limit
        threshold = bucket[need - 1]
        return max(0.0, threshold + window - moment)


class MemoryLock:
    """Именованные локи с TTL: словарь имя → (токен, срок истечения)."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._held: dict[str, tuple[str, float]] = {}
        self._tokens: dict[str, str] = {}

    def _live(self, name: str, now: float) -> tuple[str, float] | None:
        held = self._held.get(name)
        if held is not None and held[1] <= now:
            del self._held[name]
            return None
        return held

    async def acquire(self, name: str, *, ttl: float, wait: float = 0) -> bool:
        validate_ttl(ttl)
        deadline = self.clock() + wait
        while True:
            now = self.clock()
            if self._live(name, now) is None:
                token = uuid4().hex
                self._held[name] = (token, now + ttl)
                self._tokens[name] = token
                return True
            if now >= deadline:
                return False
            await asyncio.sleep(min(LOCK_POLL, max(0.0, deadline - now)))

    async def release(self, name: str) -> None:
        token = self._tokens.pop(name, None)
        if token is None:
            return
        held = self._held.get(name)
        if held is not None and held[0] == token:
            del self._held[name]

    def __call__(self, name: str, *, ttl: float, wait: float = 0) -> LockContext:
        return LockContext(self, name, ttl, wait)


class MemoryBackend:
    """Один объект, реализующий все три протокола поверх памяти."""

    def __init__(
        self,
        capacity: int = DEFAULT_CAPACITY,
        *,
        clock: Callable[[], float] = time.monotonic,
        limiter_max_keys: int = DEFAULT_MAX_KEYS,
    ) -> None:
        self._clock = clock
        self.cache = MemoryCache(capacity, clock=clock)
        self.limiter = MemoryRateLimiter(clock=clock, max_keys=limiter_max_keys)
        self.lock = MemoryLock(clock=clock)

    async def get(self, key: str) -> bytes | None:
        return await self.cache.get(key)

    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        await self.cache.set(key, value, ttl)

    async def delete(self, key: str) -> bool:
        return await self.cache.delete(key)

    async def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int:
        return await self.cache.incr(key, amount, ttl)

    async def ping(self) -> bool:
        return await self.cache.ping()

    async def close(self) -> None:
        await self.cache.close()

    async def allow(
        self,
        key: str,
        *,
        limit: int,
        window: float,
        cost: int = 1,
        now: float | None = None,
    ) -> bool:
        return await self.limiter.allow(key, limit=limit, window=window, cost=cost, now=now)

    async def retry_after(
        self,
        key: str,
        *,
        limit: int,
        window: float,
        now: float | None = None,
    ) -> float:
        return await self.limiter.retry_after(key, limit=limit, window=window, now=now)

    async def acquire(self, name: str, *, ttl: float, wait: float = 0) -> bool:
        return await self.lock.acquire(name, ttl=ttl, wait=wait)

    async def release(self, name: str) -> None:
        await self.lock.release(name)

    def __call__(self, name: str, *, ttl: float, wait: float = 0) -> LockContext:
        return self.lock(name, ttl=ttl, wait=wait)


__all__ = [
    "DEFAULT_CAPACITY",
    "MemoryBackend",
    "MemoryCache",
    "MemoryLock",
    "MemoryRateLimiter",
]
