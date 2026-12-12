"""Тесты миграций и партиций PostgreSQL на живом сервере.

DSN берётся из ``SHIELD_PG_DSN`` (через ``tests/pg_support.py``); без него весь
файл скипается. Каждый тест начинается с состояния «схема накатана, партиций и
строк ``schema_migrations`` нет», поэтому прогоны повторяемы.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import AsyncIterator, Awaitable
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from typing import Any, TypeVar

import asyncpg
import pytest
import pytest_asyncio

from app.db.pg.migrate import (
    MIGRATION_LOCK_KEY,
    SCHEMA_PATH,
    apply_schema,
    ensure_partitions,
    migrate,
    month_bounds,
    month_name,
    read_schema,
    schema_checksum,
)
from app.db.pg.pool import PgPoolConfig, open_pool, ping
from tests.pg_support import PG_DSN, available

pytestmark = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")

T = TypeVar("T")

#: Диск медленный, а сервер PG общий с другими наборами тестов: одиночный DDL
#: иногда ждёт десятки секунд (autovacuum системных каталогов). Ограничиваем
#: вызовы по времени, но с запасом, иначе тест падает от чужой нагрузки.
TIMEOUT = 120.0
#: ``migrate`` ждёт advisory-лок и катит весь DDL — это дольше обычного запроса,
#: поэтому пул теста не должен рвать ожидание дефолтным ``command_timeout=30``.
COMMAND_TIMEOUT = 300.0
#: Фиксированная «сегодня» — тесты партиций не зависят от календаря.
FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc).timestamp()


async def _bounded(awaitable: Awaitable[T], timeout: float = TIMEOUT) -> T:
    """Дождаться awaitable, но не дольше ``timeout`` (тест не должен висеть)."""
    return await asyncio.wait_for(awaitable, timeout)


async def _monthly_partitions(conn: Any) -> list[str]:
    """Имена фактических месячных партиций ``events`` (без ``events_default``)."""
    rows = await conn.fetch(
        """
        SELECT c.relname AS name
        FROM pg_class c
        JOIN pg_inherits i ON i.inhrelid = c.oid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = 'events' AND c.relname <> 'events_default'
        ORDER BY c.relname
        """
    )
    return [row["name"] for row in rows]


async def _reset_pg(conn: Any) -> None:
    """Привести БД к виду «схема есть, партиций и миграций нет»."""
    for name in await _monthly_partitions(conn):
        await conn.execute(f"DROP TABLE IF EXISTS {name}")
    # events_default не удаляем: это страховка из schema.sql, чистим только строки.
    await conn.execute("TRUNCATE events")
    await conn.execute("DELETE FROM schema_migrations")


async def _insert_event(conn: Any, created_at: int) -> str:
    """Вставить событие и вернуть имя партиции, в которую оно легло."""
    await conn.execute(
        "INSERT INTO events (chat_id, verdict, created_at) VALUES ($1, 'allow', $2)",
        1,
        created_at,
    )
    return await conn.fetchval(
        "SELECT tableoid::regclass::text FROM events WHERE created_at = $1", created_at
    )


@pytest_asyncio.fixture
async def pool() -> AsyncIterator[Any]:
    """Пул на тестовую БД; партиции/миграции вычищены до и после теста."""
    made = await _bounded(
        open_pool(PG_DSN, min_size=2, max_size=4, command_timeout=COMMAND_TIMEOUT)
    )
    try:
        async with made.acquire() as conn:
            await _bounded(_reset_pg(conn))
        yield made
    finally:
        try:
            async with made.acquire() as conn:
                await asyncio.wait_for(_reset_pg(conn), TIMEOUT)
        finally:
            await made.close()


# --------------------------------------------------------------- unit-ish -----


def test_schema_checksum_matches_file() -> None:
    """checksum — это sha256 файла, посчитанный тем же способом, что и в БД."""
    expected = hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest()
    assert schema_checksum() == expected
    assert len(schema_checksum()) == 64
    assert "CREATE TABLE IF NOT EXISTS events" in read_schema()


def test_month_helpers_roll_over_year() -> None:
    """Границы месяца — UTC, первый день 00:00:00, декабрь переходит в январь."""
    start, end = month_bounds(2026, 12)
    assert datetime.fromtimestamp(start, tz=timezone.utc) == datetime(
        2026, 12, 1, tzinfo=timezone.utc
    )
    assert datetime.fromtimestamp(end, tz=timezone.utc) == datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert end - start == 31 * 86400
    assert month_name(2027, 1) == "events_2027_01"


def test_pg_pool_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """DSN читается из окружения; пустой/отсутствующий — понятный ValueError."""
    assert PgPoolConfig.from_env({"SHIELD_PG_DSN": "  postgresql://db  "}).dsn == "postgresql://db"
    with pytest.raises(ValueError):
        PgPoolConfig.from_env({})
    monkeypatch.delenv("SHIELD_PG_DSN", raising=False)
    with pytest.raises(ValueError):
        PgPoolConfig.from_env()


# ----------------------------------------------------------------- schema -----


async def test_apply_schema_twice_writes_checksum(pool: Any) -> None:
    """Повторная накатка не падает, а версия/checksum в БД = sha256 файла."""
    expected = hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest()
    async with pool.acquire() as conn:
        await _bounded(apply_schema(conn))
        await _bounded(apply_schema(conn))
        rows = await conn.fetch("SELECT version, applied_at, checksum FROM schema_migrations")
    assert len(rows) == 1, "строка версии должна обновляться, а не дублироваться"
    assert rows[0]["version"] == "schema"
    assert rows[0]["checksum"] == expected
    assert abs(rows[0]["applied_at"] - int(time.time())) < 600


async def test_migrate_applies_schema_to_empty_namespace() -> None:
    """``apply_schema`` + ``ensure_partitions`` полностью поднимают схему с нуля.

    Отдельная схема (``shield_a1_probe``) имитирует пустую БД, не трогая ``public``.
    """
    conn = await _bounded(asyncpg.connect(PG_DSN))
    try:
        await conn.execute("DROP SCHEMA IF EXISTS shield_a1_probe CASCADE")
        await conn.execute("CREATE SCHEMA shield_a1_probe")
        await conn.execute("SET search_path TO shield_a1_probe")
        await _bounded(apply_schema(conn), timeout=180)

        expected_tables = read_schema().upper().count("CREATE TABLE IF NOT EXISTS")
        tables = await conn.fetchval(
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'shield_a1_probe'"
        )
        assert tables == expected_tables == 28

        names = await _bounded(ensure_partitions(conn, months_ahead=1, now=FIXED_NOW))
        assert names == ["events_2026_12", "events_2027_01"]
        landed = await _insert_event(conn, month_bounds(2026, 12)[0] + 60)
        assert landed == "events_2026_12"
    finally:
        await conn.execute("RESET search_path")
        await conn.execute("DROP SCHEMA IF EXISTS shield_a1_probe CASCADE")
        await conn.close()


# -------------------------------------------------------------- partitions -----


async def test_ensure_partitions_covers_current_and_ahead(pool: Any) -> None:
    """Текущий месяц + 3 вперёд, границы по UTC-месяцу, вставка идёт в свою партицию."""
    async with pool.acquire() as conn:
        names = await _bounded(ensure_partitions(conn, months_ahead=3, now=FIXED_NOW))
        assert names == [
            "events_2026_12",
            "events_2027_01",
            "events_2027_02",
            "events_2027_03",
        ]
        # повторный вызов идемпотентен и возвращает тот же список
        again = await _bounded(ensure_partitions(conn, months_ahead=3, now=FIXED_NOW))
        assert again == names
        # в pg_class видны ровно эти партиции (индексы/последовательности не в счёт)
        assert await _monthly_partitions(conn) == sorted(names)

        # границы партиции — первые числа месяцев, 00:00:00 UTC
        bound = await conn.fetchval(
            """
            SELECT pg_get_expr(c.relpartbound, c.oid)
            FROM pg_class c WHERE c.relname = $1
            """,
            "events_2027_01",
        )
        assert [int(x) for x in re.findall(r"-?\d+", bound)] == list(month_bounds(2027, 1))

        # каждая строка попадает в партицию своего месяца
        for name, (year, month) in zip(
            names, [(2026, 12), (2027, 1), (2027, 2), (2027, 3)], strict=True
        ):
            start = month_bounds(year, month)[0]
            assert await _insert_event(conn, start + 3600) == name
            assert await _insert_event(conn, month_bounds(year, month)[1] - 1) == name

        # вне известных диапазонов — в events_default, без ошибки
        assert await _insert_event(conn, 1_000_000_000) == "events_default"


async def test_ensure_partitions_idempotent_without_now(pool: Any) -> None:
    """Без ``now`` берётся текущее время; месяцы покрывают сегодняшний день."""
    async with pool.acquire() as conn:
        names = await _bounded(ensure_partitions(conn, months_ahead=3))
        today = datetime.now(timezone.utc)
        assert names[0] == month_name(today.year, today.month)
        assert len(names) == 4
        assert await _monthly_partitions(conn) == sorted(names)
        start = month_bounds(today.year, today.month)[0]
        assert await _insert_event(conn, start) == names[0]


# ----------------------------------------------------------------- migrate -----


async def test_migrate_twice_is_idempotent(pool: Any) -> None:
    """Два прогона ``migrate`` подряд: второй не падает, список партиций стабилен."""
    first = await _bounded(migrate(pool=pool))
    second = await _bounded(migrate(pool=pool))
    assert first["schema_checksum"] == second["schema_checksum"] == schema_checksum()
    assert first["partitions"] == second["partitions"]
    assert len(first["partitions"]) == 4
    async with pool.acquire() as conn:
        assert await _monthly_partitions(conn) == sorted(first["partitions"])
        assert (
            await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE version = 'schema'")
            == 1
        )


@pytest.mark.parametrize("legacy_bootstrap", [False, True])
async def test_migrate_applies_registered_version_on_fresh_and_legacy_schema(
    pool: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy_bootstrap: bool
) -> None:
    migrate_module = import_module("app.db.pg.migrate")
    version = "001_probe_version"
    (tmp_path / f"{version}.sql").write_text(
        "ALTER TABLE events ADD COLUMN sync_probe bigint;\n", encoding="utf-8"
    )
    monkeypatch.setattr(migrate_module, "MIGRATIONS_DIR", tmp_path)
    async with pool.acquire() as conn:
        await conn.execute("CREATE SCHEMA shield_bootstrap_versions_probe")
    try:
        async with asyncpg.create_pool(
            PG_DSN,
            min_size=1,
            max_size=1,
            command_timeout=COMMAND_TIMEOUT,
            server_settings={"search_path": "shield_bootstrap_versions_probe"},
        ) as probe_pool:
            if legacy_bootstrap:
                async with probe_pool.acquire() as conn:
                    await _bounded(apply_schema(conn))
            await _bounded(migrate(pool=probe_pool))
            await _bounded(migrate(pool=probe_pool))  # ADD COLUMN must be skipped on repeat
            async with probe_pool.acquire() as conn:
                assert await conn.fetchval(
                    "SELECT checksum FROM schema_migrations WHERE version = $1", version
                )
                assert await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_attribute "
                    "WHERE attrelid = 'events_default'::regclass AND attname = 'sync_probe')"
                )
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DROP SCHEMA shield_bootstrap_versions_probe CASCADE")


async def test_migrate_concurrent_is_serialized_by_advisory_lock(pool: Any) -> None:
    """Два параллельных ``migrate`` не мешают друг другу (advisory lock)."""
    results = await _bounded(
        asyncio.gather(migrate(pool=pool), migrate(pool=pool)), timeout=TIMEOUT * 2
    )
    assert [item["schema_checksum"] for item in results] == [schema_checksum()] * 2
    assert results[0]["partitions"] == results[1]["partitions"]
    assert isinstance(MIGRATION_LOCK_KEY, int)
    async with pool.acquire() as conn:
        # лок отпущен: тот же ключ берётся сразу
        assert await conn.fetchval("SELECT pg_try_advisory_lock($1)", MIGRATION_LOCK_KEY)
        await conn.fetchval("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_KEY)


async def test_migrate_uses_env_dsn(monkeypatch: pytest.MonkeyPatch, pool: Any) -> None:
    """``migrate()`` без аргументов поднимает пул сам из ``SHIELD_PG_DSN``."""
    monkeypatch.setenv("SHIELD_PG_DSN", PG_DSN)
    summary = await _bounded(migrate())
    assert summary["schema_checksum"] == schema_checksum()
    assert len(summary["partitions"]) == 4
    async with pool.acquire() as conn:
        assert await _monthly_partitions(conn) == sorted(summary["partitions"])


async def test_migrate_without_dsn_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без DSN и без пула — сразу ``ValueError``, а не висящее соединение."""
    monkeypatch.delenv("SHIELD_PG_DSN", raising=False)
    with pytest.raises(ValueError):
        await migrate()


# -------------------------------------------------------------------- pool -----


async def test_open_pool_and_ping() -> None:
    """Свежий пул отвечает, закрытый — нет (``ping`` не бросает)."""
    extra = await _bounded(open_pool(PG_DSN, min_size=1, max_size=2))
    assert await _bounded(ping(extra)) is True
    await extra.close()
    assert await ping(extra) is False
