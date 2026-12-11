"""Фабрика слоя кеша: Redis при доступности, иначе память.

Один вызов ``make_cache()`` прячет выбор бэкенда от потребителей. Если URL
Redis задан, но сервер не отвечает за отведённый таймаут, честно откатываемся
в память и пишем предупреждение — приложение не падает из-за отсутствия Redis.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.cache.base import CacheBackend, DistributedLock, RateLimiter
from app.cache.memory import DEFAULT_CAPACITY, MemoryBackend

logger = logging.getLogger(__name__)

DEFAULT_PING_TIMEOUT = 0.2
DEFAULT_READY_TIMEOUT = 0.2


@dataclass(frozen=True, slots=True)
class Cache:
    """Фасад: кеш, лимитер и локи на одном бэкенде."""

    cache: CacheBackend
    limiter: RateLimiter
    lock: DistributedLock
    backend_name: str

    @property
    def backend(self) -> CacheBackend:
        """Псевдоним ``cache`` для читаемости у потребителей."""
        return self.cache

    async def get(self, key: str) -> bytes | None:
        return await self.cache.get(key)

    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        await self.cache.set(key, value, ttl)

    async def delete(self, key: str) -> bool:
        return await self.cache.delete(key)

    async def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int:
        return await self.cache.incr(key, amount, ttl)

    async def ping(self) -> bool:
        try:
            return bool(await self.cache.ping())
        except Exception:  # noqa: BLE001 - health probe must not explode
            return False

    async def close(self) -> None:
        await self.cache.close()


def _redis_url(url: str | None, env: Mapping[str, str] | None) -> str:
    """URL из аргумента или ``SHIELD_REDIS_URL``/``REDIS_URL``."""
    if url is not None and url.strip():
        return url.strip()
    source = os.environ if env is None else env
    return (source.get("SHIELD_REDIS_URL") or source.get("REDIS_URL") or "").strip()


def _memory_cache(capacity: int, clock: Any) -> Cache:
    backend = MemoryBackend(capacity, clock=clock or time.monotonic)
    return Cache(
        cache=backend.cache,
        limiter=backend.limiter,
        lock=backend.lock,
        backend_name="memory",
    )


async def _close_client(client: Any) -> None:
    closer = getattr(client, "aclose", None) or getattr(client, "close", None)
    if closer is None:
        return
    try:
        result = closer()
        if asyncio.iscoroutine(result):
            await result
    except Exception:  # noqa: BLE001 - закрытие не должно падать
        logger.debug("не удалось закрыть Redis-клиент", exc_info=True)


async def make_cache(
    *,
    url: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_PING_TIMEOUT,
    capacity: int = DEFAULT_CAPACITY,
    clock: Any = None,
) -> Cache:
    """Собрать кеш: Redis, если он задан и доступен, иначе память."""
    redis_url = _redis_url(url, env)
    if not redis_url:
        logger.info("Redis URL не задан — кеш/лимиты/локи в памяти")
        return _memory_cache(capacity, clock)

    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            redis_url,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
        )
    except Exception:  # noqa: BLE001 - нет клиента/битый URL → память
        # URL не логируем: в нём может быть пароль.
        logger.warning("Redis-клиент не создан — fallback в память", exc_info=True)
        return _memory_cache(capacity, clock)

    try:
        available = bool(await asyncio.wait_for(client.ping(), timeout))
    except Exception:  # noqa: BLE001 - таймаут/сеть → память
        available = False

    if not available:
        await _close_client(client)
        logger.warning("Redis не ответил за %.2f с — fallback в память", timeout)
        return _memory_cache(capacity, clock)

    from app.cache.redis import RedisCache, RedisLock, RedisRateLimiter

    return Cache(
        cache=RedisCache(client),
        limiter=RedisRateLimiter(client),
        lock=RedisLock(client),
        backend_name="redis",
    )


__all__ = ["Cache", "DEFAULT_PING_TIMEOUT", "make_cache"]
