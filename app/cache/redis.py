"""Реализации кеша, лимитера и локов на ``redis.asyncio.Redis``.

Импорт самого ``redis`` ленивый: модуль можно импортировать без установленного
клиента, а соединение передаётся снаружи (см. ``factory.make_cache``). Это же
позволяет подменять клиент на ``fakeredis`` в тестах без сети.

Лимитер построен на ZSET: каждая попытка — член с score = время. Старые члены
вычищаются по диапазону. Атомарность между клиентами — через ``WATCH``/
``MULTI``; Lua не используется, чтобы не тянуть зависимость ``lupa``.
Освобождение лока — compare-and-delete по токену, тоже через ``WATCH``.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.cache.base import LockContext, caller_clock, validate_rate_args, validate_ttl

if TYPE_CHECKING:  # pragma: no cover - только для типов
    from collections.abc import Callable

LOCK_POLL = 0.05


def _as_bytes(value: Any) -> bytes | None:
    """Привести ответ Redis к ``bytes`` (клиент может вернуть ``str``)."""
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return str(value).encode()


def _px(ttl: float) -> int:
    """TTL в секундах → миллисекунды для ``PX``, минимум 1 мс."""
    return max(1, int(ttl * 1000))


class RedisCache:
    """Кеш на Redis с TTL и ``INCRBY``."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def get(self, key: str) -> bytes | None:
        return _as_bytes(await self.client.get(key))

    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        if ttl is not None and ttl <= 0:
            await self.client.delete(key)
            return
        if ttl is None:
            await self.client.set(key, value)
        else:
            await self.client.set(key, value, px=_px(ttl))

    async def delete(self, key: str) -> bool:
        return bool(await self.client.delete(key))

    async def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int:
        if ttl is not None and ttl <= 0:
            if not await self.client.exists(key):
                return amount
        elif ttl is not None:
            # Срок ставим только при создании ключа, существующий не трогаем.
            await self.client.set(key, b"0", nx=True, px=_px(ttl))
        try:
            return int(await self.client.incrby(key, amount))
        except Exception as exc:  # noqa: BLE001 - нормализуем ошибку клиента
            from redis.exceptions import ResponseError

            if isinstance(exc, ResponseError):
                raise ValueError(f"значение ключа {key!r} не является числом") from exc
            raise

    async def ping(self) -> bool:
        try:
            return bool(await self.client.ping())
        except Exception:  # noqa: BLE001 - health probe must not explode
            return False

    async def close(self) -> None:
        closer = getattr(self.client, "aclose", None) or getattr(self.client, "close", None)
        if closer is not None:
            result = closer()
            if asyncio.iscoroutine(result):
                await result


class RedisRateLimiter:
    """Скользящее окно на ZSET с atomic-проверкой через WATCH/MULTI."""

    def __init__(
        self,
        client: Any,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.client = client
        self.clock = clock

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
        cutoff = moment - window
        while True:
            pipe = self.client.pipeline(transaction=True)
            try:
                await pipe.watch(key)
                await pipe.zremrangebyscore(key, "-inf", cutoff)
                count = int(await pipe.zcard(key))
                if count + cost > limit:
                    await pipe.unwatch()
                    return False
                members = {f"{moment}:{uuid4().hex}:{i}": moment for i in range(cost)}
                pipe.multi()
                pipe.zadd(key, members)
                pipe.expire(key, max(1, int(window) + 1))
                await pipe.execute()
                return True
            except _watch_error():
                continue
            finally:
                await pipe.reset()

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
        cutoff = moment - window
        while True:
            pipe = self.client.pipeline(transaction=True)
            try:
                await pipe.watch(key)
                await pipe.zremrangebyscore(key, "-inf", cutoff)
                count = int(await pipe.zcard(key))
                if count + 1 <= limit:
                    await pipe.unwatch()
                    return 0.0
                need = count + 1 - limit
                rows = await pipe.zrange(key, 0, need - 1, withscores=True)
                threshold = float(rows[need - 1][1])
                return max(0.0, threshold + window - moment)
            except _watch_error():
                continue
            finally:
                await pipe.reset()


class RedisLock:
    """Лок на ``SET NX PX``; снятие только своим токеном (compare-and-delete)."""

    def __init__(
        self,
        client: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.clock = clock
        self._tokens: dict[str, str] = {}

    async def acquire(self, name: str, *, ttl: float, wait: float = 0) -> bool:
        validate_ttl(ttl)
        token = uuid4().hex
        deadline = self.clock() + wait
        while True:
            ok = await self.client.set(name, token, nx=True, px=_px(ttl))
            if ok:
                self._tokens[name] = token
                return True
            now = self.clock()
            if now >= deadline:
                return False
            await asyncio.sleep(min(LOCK_POLL, max(0.0, deadline - now)))

    async def release(self, name: str) -> None:
        token = self._tokens.pop(name, None)
        if token is None:
            return
        expected = token.encode()
        while True:
            pipe = self.client.pipeline(transaction=True)
            try:
                await pipe.watch(name)
                current = _as_bytes(await pipe.get(name))
                if current != expected:
                    await pipe.unwatch()
                    return
                pipe.multi()
                pipe.delete(name)
                await pipe.execute()
                return
            except _watch_error():
                continue
            finally:
                await pipe.reset()

    def __call__(self, name: str, *, ttl: float, wait: float = 0) -> LockContext:
        return LockContext(self, name, ttl, wait)


def _watch_error() -> type[Exception]:
    """Класс ``WatchError`` без импорта redis на уровне модуля."""
    from redis.exceptions import WatchError

    return WatchError


__all__ = ["RedisCache", "RedisLock", "RedisRateLimiter"]
