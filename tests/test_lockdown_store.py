"""Тесты нейтрального порта ``LockdownStore`` и его SQLite/PG реализаций.

Проверяем контракт хранения режимов чата: ``put``/``get``/``remove``/
``add_kicked``/``due``, сохранение прав при повторном включении, границу
``until <= now``. PG-паритет — отдельным тестом, который скипается без
``SHIELD_PG_DSN`` (живой Postgres в прогоне не поднимается).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
import pytest_asyncio

from app.services.lockdown import (
    RAID,
    RO,
    Lockdown,
    LockdownRepository,
    LockdownService,
    LockdownStore,
    SqliteLockdownStore,
)
from tests.pg_support import PG_DSN
from tests.pg_support import available as pg_available

requires_pg = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

CHAT = -1001
CHAT2 = -1002

#: DDL как в ``migrations/007_lockdown.sql`` (поля и PK совпадают).
_DDL = """
CREATE TABLE IF NOT EXISTS lockdowns (
    chat_id          INTEGER NOT NULL,
    kind             TEXT    NOT NULL CHECK (kind IN ('ro', 'raid')),
    until            INTEGER,
    permissions_json TEXT,
    kicked           INTEGER NOT NULL DEFAULT 0,
    created_by       INTEGER,
    created_at       INTEGER NOT NULL,
    PRIMARY KEY (chat_id, kind)
)
"""


@pytest_asyncio.fixture
async def sqlite_store() -> AsyncIterator[SqliteLockdownStore]:
    """Свежая SQLite-таблица ``lockdowns`` под каждый тест."""
    conn = await aiosqlite.connect(":memory:")
    await conn.execute(_DDL)
    await conn.commit()
    try:
        yield SqliteLockdownStore(conn)
    finally:
        await conn.close()


# --- SQLite-контракт ---------------------------------------------------------


async def test_put_get_roundtrip(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(
        CHAT, RO, until=100, now=10, permissions_json='{"can_send_messages": true}', created_by=7
    )

    state = await sqlite_store.get(CHAT, RO)

    assert state == Lockdown(CHAT, RO, 100, '{"can_send_messages": true}', 0, 7, 10)
    assert await sqlite_store.get(CHAT, RAID) is None


async def test_repeat_put_updates_only_until(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(
        CHAT, RO, until=100, now=10, permissions_json='{"a": true}', created_by=7
    )
    # Повторное включение: новый срок, но права/автор/создание не трогаем.
    await sqlite_store.put(
        CHAT, RO, until=200, now=20, permissions_json='{"a": false}', created_by=9
    )

    state = await sqlite_store.get(CHAT, RO)

    assert state is not None
    assert state.until == 200
    assert state.permissions_json == '{"a": true}'
    assert state.created_by == 7
    assert state.created_at == 10


async def test_remove_reports_whether_row_existed(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(CHAT, RAID, until=100, now=10)

    assert await sqlite_store.remove(CHAT, RAID) is True
    assert await sqlite_store.remove(CHAT, RAID) is False
    assert await sqlite_store.get(CHAT, RAID) is None


async def test_add_kicked_counts_only_raid(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(CHAT, RAID, until=100, now=10)
    await sqlite_store.put(CHAT, RO, until=100, now=10)

    assert await sqlite_store.add_kicked(CHAT) == 1
    assert await sqlite_store.add_kicked(CHAT) == 2
    # Нет raid-строки — счётчик остаётся 0, ro не затрагивается.
    assert await sqlite_store.add_kicked(CHAT2) == 0
    ro = await sqlite_store.get(CHAT, RO)
    assert ro is not None and ro.kicked == 0


async def test_due_includes_until_boundary_and_skips_null(
    sqlite_store: SqliteLockdownStore,
) -> None:
    await sqlite_store.put(CHAT, RAID, until=80, now=10)  # попадёт в due(100)
    await sqlite_store.put(CHAT, RO, until=200, now=10)  # позже due(100)
    await sqlite_store.put(CHAT2, RO, until=None, now=10)  # бессрочный — не due

    assert [(s.chat_id, s.kind) for s in await sqlite_store.due(100)] == [(CHAT, RAID)]
    # Граница включительна: until == now снимается.
    at_boundary = {(s.chat_id, s.kind) for s in await sqlite_store.due(200)}
    assert at_boundary == {(CHAT, RAID), (CHAT, RO)}
    # Бессрочный режим (until IS NULL) в due не попадает никогда.
    assert (CHAT2, RO) not in {(s.chat_id, s.kind) for s in await sqlite_store.due(10**9)}


def test_sqlite_store_satisfies_port() -> None:
    # ``LockdownRepository`` — прежнее имя той же SQLite-реализации.
    assert LockdownRepository is SqliteLockdownStore
    assert issubclass(SqliteLockdownStore, LockdownStore)


async def test_service_accepts_conn_and_store(sqlite_store: SqliteLockdownStore) -> None:
    conn = sqlite_store.conn
    by_conn = LockdownService(object(), conn)
    assert isinstance(by_conn.repo, SqliteLockdownStore)
    assert by_conn.events is not None  # журнал строится из соединения

    by_store = LockdownService(object(), sqlite_store)
    assert by_store.repo is sqlite_store
    assert by_store.events is None  # PG-путь: журнал не подключён


class _StaleDueStore:
    """``due`` отдаёт устаревший снимок, ``get`` — уже продлённую строку."""

    def __init__(self, snapshot: Lockdown, fresh: Lockdown) -> None:
        self._snapshot = snapshot
        self._fresh = fresh
        self.get_calls = 0

    async def get(self, chat_id: int, kind: str) -> Lockdown | None:
        self.get_calls += 1
        return self._fresh

    async def put(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover - не вызывается
        raise AssertionError("put не должен вызываться при истечении")

    async def remove(self, chat_id: int, kind: str) -> bool:  # pragma: no cover
        return False

    async def add_kicked(self, chat_id: int) -> int:  # pragma: no cover
        return 0

    async def due(self, now: int) -> list[Lockdown]:
        return [self._snapshot]


async def test_expire_due_skips_lockdown_extended_concurrently() -> None:
    """Пока обрабатывали снимок, режим продлили — истечение не должно его снять."""
    snapshot = Lockdown(
        CHAT, RO, until=50, permissions_json=None, kicked=0, created_by=None, created_at=10
    )
    fresh = Lockdown(
        CHAT, RO, until=10_000, permissions_json=None, kicked=0, created_by=None, created_at=10
    )
    store = _StaleDueStore(snapshot, fresh)
    service = LockdownService(SimpleNamespace(), store, clock=lambda: 100)

    assert await service.expire_due() == []
    assert store.get_calls == 1


# --- PG-паритет (скип без DSN) ----------------------------------------------


def _norm(state: Lockdown | None) -> tuple[Any, ...] | None:
    """Нормализуем DTO для сравнения: JSONB-текст парсим (формат разный)."""
    if state is None:
        return None
    perms = None if state.permissions_json is None else json.loads(state.permissions_json)
    return (
        state.chat_id,
        state.kind,
        state.until,
        perms,
        state.kicked,
        state.created_by,
        state.created_at,
    )


async def _run_scenario(store: LockdownStore) -> dict[str, Any]:
    """Одинаковый сценарий на любом бэкенде; возвращает нормализованный отчёт."""
    await store.put(CHAT, RO, until=100, now=10, permissions_json='{"a": true}', created_by=7)
    first = _norm(await store.get(CHAT, RO))
    # Повтор: меняется только срок, права/автор/created_at сохраняются.
    await store.put(CHAT, RO, until=200, now=20, permissions_json='{"a": false}', created_by=9)
    second = _norm(await store.get(CHAT, RO))

    await store.put(CHAT, RAID, until=80, now=10, created_by=7)
    kicked = [await store.add_kicked(CHAT), await store.add_kicked(CHAT)]

    await store.put(CHAT2, RO, until=None, now=10)  # бессрочный
    due100 = sorted((s.chat_id, s.kind) for s in await store.due(100))
    due200 = sorted((s.chat_id, s.kind) for s in await store.due(200))

    removed1 = await store.remove(CHAT, RO)
    removed2 = await store.remove(CHAT, RO)
    gone = _norm(await store.get(CHAT, RO))
    return {
        "first": first,
        "second": second,
        "kicked": kicked,
        "due100": due100,
        "due200": due200,
        "removed": [removed1, removed2],
        "gone": gone,
    }


@requires_pg
async def test_pg_matches_sqlite(sqlite_store: SqliteLockdownStore) -> None:
    from app.db.pg.lockdown import PgLockdownStore
    from tests.pg_support import driver_kind as pg_driver_kind

    if pg_driver_kind() != "asyncpg":
        pytest.skip("PgLockdownStore работает только с asyncpg")

    import asyncpg

    conn = await asyncpg.connect(PG_DSN)
    try:
        # Чистим только свою таблицу в своей БД и гоняем тот же сценарий.
        await conn.execute("DELETE FROM lockdowns")
        pg_store = PgLockdownStore(conn)
        assert await _run_scenario(pg_store) == await _run_scenario(sqlite_store)
    finally:
        await conn.close()
