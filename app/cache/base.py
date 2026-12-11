"""Контракты слоя кеша, лимитов и распределённых локов.

Модуль не зависит ни от Redis, ни от Telegram: здесь только протоколы и
общие вспомогательные типы. Реализации (в памяти и на Redis) обязаны вести
себя одинаково — потребители (PostgreSQL-бэкенд, AI-роутер) не должны знать,
какой бэкенд выбран.

Все аннотации — ``from __future__ import annotations``: протоколы не тянут
зависимостей во время импорта.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol, runtime_checkable


class LockTimeout(TimeoutError):
    """Не удалось получить распределённый лок за отведённое время."""

    def __init__(self, name: str) -> None:
        super().__init__(f"не удалось получить лок {name!r}")
        self.name = name


@runtime_checkable
class CacheBackend(Protocol):
    """Базовое key-value хранилище с TTL и атомарным счётчиком."""

    async def get(self, key: str) -> bytes | None:
        """Вернуть значение или ``None``, если ключа нет/он истёк."""
        ...

    async def set(self, key: str, value: bytes, ttl: float | None = None) -> None:
        """Записать значение; ``ttl`` в секундах, ``None`` — без срока."""
        ...

    async def delete(self, key: str) -> bool:
        """Удалить ключ; ``True``, если он существовал."""
        ...

    async def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int:
        """Атомарно увеличить числовой счётчик и вернуть новое значение.

        ``ttl`` задаёт срок жизни только при создании ключа.
        """
        ...

    async def ping(self) -> bool:
        """Проверка живости бэкенда; не бросает исключений."""
        ...

    async def close(self) -> None:
        """Освободить ресурсы; повторный вызов безопасен."""
        ...


@runtime_checkable
class RateLimiter(Protocol):
    """Скользящее окно: не больше ``limit`` единиц за ``window`` секунд."""

    async def allow(
        self,
        key: str,
        *,
        limit: int,
        window: float,
        cost: int = 1,
        now: float | None = None,
    ) -> bool:
        """Проверить и учесть ``cost`` единиц; ``False`` — лимит исчерпан."""
        ...

    async def retry_after(
        self,
        key: str,
        *,
        limit: int,
        window: float,
        now: float | None = None,
    ) -> float:
        """Сколько секунд ждать до следующего слота; ``0`` — можно сейчас."""
        ...


@runtime_checkable
class DistributedLock(Protocol):
    """Именованные локи с TTL и безопасным освобождением по токену."""

    async def acquire(self, name: str, *, ttl: float, wait: float = 0) -> bool:
        """Захватить лок; при ``wait > 0`` ждать до истечения этого срока."""
        ...

    async def release(self, name: str) -> None:
        """Освободить лок, только если он принадлежит этому объекту."""
        ...

    def __call__(self, name: str, *, ttl: float, wait: float = 0) -> LockContext:
        """Контекстный менеджер: ``async with lock(name, ttl=...)``."""
        ...


class LockContext(AbstractAsyncContextManager[None]):
    """Обёртка для ``async with``: берёт лок на входе, отдаёт на выходе.

    Разделяется обеими реализациями ``DistributedLock``, чтобы семантика не
    расходилась: если лок занят, ``__aenter__`` бросает ``LockTimeout``.
    """

    __slots__ = ("_lock", "_name", "_ttl", "_wait")

    def __init__(self, lock: DistributedLock, name: str, ttl: float, wait: float) -> None:
        self._lock = lock
        self._name = name
        self._ttl = ttl
        self._wait = wait

    async def __aenter__(self) -> None:
        acquired = await self._lock.acquire(self._name, ttl=self._ttl, wait=self._wait)
        if not acquired:
            raise LockTimeout(self._name)

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self._lock.release(self._name)


def validate_rate_args(*, limit: int, window: float, cost: int = 1) -> None:
    """Общая проверка аргументов лимитера — одинаково для всех бэкендов."""
    if limit <= 0:
        raise ValueError("limit должен быть положительным")
    if window <= 0:
        raise ValueError("window должен быть положительным")
    if cost <= 0:
        raise ValueError("cost должен быть положительным")


def validate_ttl(ttl: float) -> None:
    """TTL лока обязан быть положительным."""
    if ttl <= 0:
        raise ValueError("ttl лока должен быть положительным")


def caller_clock(now: float | None, clock: Callable[[], float]) -> float:
    """Вернуть переданное время или текущее по часам бэкенда."""
    return clock() if now is None else now


__all__ = [
    "CacheBackend",
    "DistributedLock",
    "LockContext",
    "LockTimeout",
    "RateLimiter",
    "caller_clock",
    "validate_rate_args",
    "validate_ttl",
]
