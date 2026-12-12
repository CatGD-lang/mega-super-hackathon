"""`open_pool`/`ping`: параметры пула и поведение при сбоях (без сети/PG).

Тесты подменяют ``asyncpg.create_pool``: проверяем, что обёртка честно
прокидывает таймауты (`command_timeout`, `timeout` установления соединения),
не оставляет «полуоткрытых» пулов и что `ping` не бросает исключений.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.db.pg import pool as pool_module
from app.db.pg.pool import (
    DEFAULT_COMMAND_TIMEOUT,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_MAX_SIZE,
    DEFAULT_MIN_SIZE,
    open_pool,
    ping,
)

DSN = "postgresql://postgres@127.0.0.1:55432/shield_test"


class FakeConn:
    def __init__(self, value: Any = 1) -> None:
        self.value = value
        self.queries: list[str] = []

    async def fetchval(self, query: str) -> Any:
        self.queries.append(query)
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


class FakeAcquire:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn

    async def __aenter__(self) -> FakeConn:
        return self.conn

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakePool:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.closed = False

    def acquire(self) -> FakeAcquire:
        return FakeAcquire(self.conn)

    async def close(self) -> None:
        self.closed = True


def _install_create_pool(
    monkeypatch: pytest.MonkeyPatch, conn: FakeConn
) -> tuple[FakePool, list[dict[str, Any]]]:
    fake_pool = FakePool(conn)
    calls: list[dict[str, Any]] = []

    async def fake_create_pool(dsn: str, **kwargs: Any) -> FakePool:
        calls.append({"dsn": dsn, **kwargs})
        return fake_pool

    monkeypatch.setattr(pool_module.asyncpg, "create_pool", fake_create_pool)
    return fake_pool, calls


async def test_open_pool_passes_defaults_and_checks_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn(1)
    fake_pool, calls = _install_create_pool(monkeypatch, conn)

    pool = await open_pool(DSN)

    assert pool is fake_pool
    assert conn.queries == ["SELECT 1"]
    assert calls == [
        {
            "dsn": DSN,
            "min_size": DEFAULT_MIN_SIZE,
            "max_size": DEFAULT_MAX_SIZE,
            "command_timeout": DEFAULT_COMMAND_TIMEOUT,
            "timeout": DEFAULT_CONNECT_TIMEOUT,
            "server_settings": {"application_name": "shield"},
        }
    ]
    assert fake_pool.closed is False


async def test_open_pool_honours_explicit_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, calls = _install_create_pool(monkeypatch, FakeConn(1))

    await open_pool(
        DSN,
        min_size=2,
        max_size=7,
        command_timeout=180.0,
        timeout=15.5,
        server_settings={"application_name": "migrator"},
    )

    call = calls[0]
    assert call["min_size"] == 2
    assert call["max_size"] == 7
    assert call["command_timeout"] == 180.0
    assert call["timeout"] == 15.5
    assert call["server_settings"] == {"application_name": "migrator"}


async def test_open_pool_closes_pool_when_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeConn(RuntimeError("boom"))
    fake_pool, _ = _install_create_pool(monkeypatch, conn)

    with pytest.raises(RuntimeError, match="boom"):
        await open_pool(DSN)

    assert fake_pool.closed is True


async def test_ping_true_and_false_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok_pool = FakePool(FakeConn(1))
    assert await ping(ok_pool) is True

    broken = FakePool(FakeConn(RuntimeError("down")))
    assert await ping(broken) is False


async def test_ping_false_when_acquire_fails() -> None:
    class BrokenPool:
        def acquire(self) -> FakeAcquire:
            raise ConnectionError("no connection")

    assert await ping(BrokenPool()) is False
