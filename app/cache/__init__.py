"""Единый слой кеша, лимитов и распределённых локов Phylax Chat Manager.

Публичный API:

    from app.cache import Cache, RateLimiter, DistributedLock, CacheBackend, make_cache

Потребители (PostgreSQL-бэкенд, AI-роутер) работают только через протоколы и
фасад ``Cache`` — выбор Redis/памяти остаётся внутри ``make_cache``.
"""

from __future__ import annotations

from app.cache.base import (
    CacheBackend,
    DistributedLock,
    LockContext,
    LockTimeout,
    RateLimiter,
)
from app.cache.factory import Cache, make_cache
from app.cache.memory import MemoryBackend, MemoryCache, MemoryLock, MemoryRateLimiter

__all__ = [
    "Cache",
    "CacheBackend",
    "DistributedLock",
    "LockContext",
    "LockTimeout",
    "MemoryBackend",
    "MemoryCache",
    "MemoryLock",
    "MemoryRateLimiter",
    "RateLimiter",
    "make_cache",
]
