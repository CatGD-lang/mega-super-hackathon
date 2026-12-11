"""Тесты слоя кеша/лимитов/локов: память и fakeredis, одинаковая семантика."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import fakeredis.aioredis
import pytest

from app.cache import (
    CacheBackend,
    DistributedLock,
    LockTimeout,
    MemoryBackend,
    MemoryCache,
    MemoryLock,
    MemoryRateLimiter,
    RateLimiter,
    make_cache,
)
from app.cache.redis import RedisCache, RedisLock, RedisRateLimiter


class FakeClock:
    """Управляемые часы для кеша и лимитера (не для локов с ожиданием)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    """Набор из трёх компонентов на одном бэкенде."""

    kind: str
    cache: Any
    limiter: Any
    lock: Any
    clock: FakeClock = field(default_factory=FakeClock)
    redis_client: Any = None

    @property
    def ttl(self) -> float:
        """TTL кеша: в памяти управляем часами, в Redis — реальная пауза."""
        return 10.0 if self.kind == "memory" else 0.05

    async def expire(self) -> None:
        if self.kind == "memory":
            self.clock.now += self.ttl + 1.0
        else:
            await asyncio.sleep(self.ttl + 0.03)


@pytest.fixture(params=["memory", "redis"])
async def env(request: pytest.FixtureRequest) -> Any:
    clock = FakeClock()
    if request.param == "memory":
        yield Env(
            kind="memory",
            cache=MemoryCache(capacity=8, clock=clock),
            limiter=MemoryRateLimiter(clock=clock),
            lock=MemoryLock(),
            clock=clock,
        )
        return
    client = fakeredis.aioredis.FakeRedis()
    try:
        yield Env(
            kind="redis",
            cache=RedisCache(client),
            limiter=RedisRateLimiter(client, clock=clock),
            lock=RedisLock(client),
            clock=clock,
            redis_client=client,
        )
    finally:
        await client.aclose()


async def test_cache_set_get_delete(env: Env) -> None:
    assert await env.cache.get("k") is None
    await env.cache.set("k", b"value")
    assert await env.cache.get("k") == b"value"
    assert await env.cache.delete("k") is True
    assert await env.cache.delete("k") is False
    assert await env.cache.get("k") is None


async def test_cache_ttl_expiration(env: Env) -> None:
    await env.cache.set("temp", b"live", ttl=env.ttl)
    assert await env.cache.get("temp") == b"live"
    await env.expire()
    assert await env.cache.get("temp") is None


async def test_cache_incr(env: Env) -> None:
    assert await env.cache.incr("counter") == 1
    assert await env.cache.incr("counter", 2) == 3


async def test_memory_lru_eviction() -> None:
    clock = FakeClock()
    cache = MemoryCache(capacity=2, clock=clock)
    await cache.set("a", b"1")
    await cache.set("b", b"2")
    assert await cache.get("a") == b"1"  # обращение делает «a» свежим
    await cache.set("c", b"3")  # должен вытесниться «b» как самый старый
    assert await cache.get("b") is None
    assert await cache.get("a") == b"1"
    assert await cache.get("c") == b"3"


async def test_sliding_window_allows_exactly_limit(env: Env) -> None:
    results = [await env.limiter.allow("rl", limit=20, window=60.0) for _ in range(21)]
    assert results.count(True) == 20
    assert results[-1] is False


async def test_sliding_window_respects_cost(env: Env) -> None:
    assert await env.limiter.allow("c", limit=5, window=60.0, cost=3, now=10.0) is True
    assert await env.limiter.allow("c", limit=5, window=60.0, cost=3, now=10.0) is False
    assert await env.limiter.allow("c", limit=5, window=60.0, cost=2, now=10.0) is True


async def test_retry_after(env: Env) -> None:
    key = "rl2"
    for _ in range(20):
        assert await env.limiter.allow(key, limit=20, window=60.0, now=1000.0)
    assert await env.limiter.retry_after(key, limit=20, window=60.0, now=1000.0) == pytest.approx(
        60.0
    )
    assert await env.limiter.allow(key, limit=20, window=60.0, now=1000.0) is False
    assert await env.limiter.retry_after(key, limit=20, window=60.0, now=1030.0) == pytest.approx(
        30.0
    )
    assert await env.limiter.allow(key, limit=20, window=60.0, now=1060.5) is True


async def test_lock_second_acquire_times_out(env: Env) -> None:
    assert await env.lock.acquire("job", ttl=30.0) is True
    started = time.monotonic()
    assert await env.lock.acquire("job", ttl=30.0, wait=0.1) is False
    assert time.monotonic() - started >= 0.08


async def test_lock_context_manager_releases(env: Env) -> None:
    async with env.lock("ctx", ttl=30.0):
        with pytest.raises(LockTimeout):
            async with env.lock("ctx", ttl=30.0):
                pass
    # После выхода из контекста лок должен быть свободен.
    assert await env.lock.acquire("ctx", ttl=1.0) is True


async def test_release_with_foreign_token_does_not_unlock(env: Env) -> None:
    assert await env.lock.acquire("guard", ttl=30.0) is True
    # Подменяем владельца «чужим» токеном в хранилище.
    if env.kind == "memory":
        env.lock._held["guard"] = ("foreign-token", time.monotonic() + 30.0)
    else:
        await env.redis_client.set("guard", "foreign-token")
    await env.lock.release("guard")
    # Чужой токен не снят: лок по-прежнему занят.
    assert await env.lock.acquire("guard", ttl=1.0) is False


def test_memory_backend_satisfies_protocols() -> None:
    backend = MemoryBackend()
    assert isinstance(backend, CacheBackend)
    assert isinstance(backend, RateLimiter)
    assert isinstance(backend, DistributedLock)


async def test_factory_without_url_uses_memory() -> None:
    cache = await make_cache(env={})
    try:
        assert cache.backend_name == "memory"
        await cache.set("k", b"v")
        assert await cache.get("k") == b"v"
    finally:
        await cache.close()


async def test_factory_falls_back_when_redis_unavailable() -> None:
    cache = await make_cache(url="redis://127.0.0.1:1/0", timeout=0.2)
    try:
        assert cache.backend_name == "memory"
        assert await cache.ping() is True
        await cache.set("k", b"v")
        assert await cache.get("k") == b"v"
    finally:
        await cache.close()
