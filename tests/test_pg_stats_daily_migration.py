"""Миграция ``004_stats_daily_org_scope``: org-ключ и карантин старых строк.

``db/pg/schema.sql`` намеренно остаётся baseline со старым PK
``(chat_id, day, verdict)``: и свежая, и старая база приводятся к новой сетке
мигратором. Статический тест читает файл миграции и работает без PostgreSQL,
заодно защищая baseline от случайного изменения. PG-тесты поднимают
одноразовую схему, накатывают baseline и имитируют базу, созданную до ``004``.
После миграции проверяется:

* первый исполняемый оператор — ACCESS EXCLUSIVE lock (cutover без гонки);
* старые строки не переносятся в новую сетку, а лежат в ``stats_daily_legacy_004``;
* новый уникальный ключ различает организации и считает NULL отдельным значением;
* роллап пишет org-scoped строки и повторный прогон идемпотентен.

Без ``SHIELD_PG_DSN`` PG-тесты скипаются, живой ``public`` не затрагивается.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from app.db.pg.migrate import MIGRATIONS_DIR, apply_schema, read_schema
from app.db.pg.rollups import day_bounds, rollup_day
from app.db.schema.versions import apply_registry, load_migrations
from tests.pg_support import PG_DSN, available

VERSION = "004_stats_daily_org_scope"
CONSTRAINT = "stats_daily_chat_org_day_verdict_key"
LEGACY_TABLE = "stats_daily_legacy_004"
DAY = dt.date(2023, 11, 14)
COMMAND_TIMEOUT = 300.0

requires_pg = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")


def _registry() -> Any:
    """Реестр реальных миграций репозитория."""
    return load_migrations(MIGRATIONS_DIR)


def _migration() -> Any:
    """Наша миграция из реестра (проверяет формат версии и транзакционность)."""
    return next(item for item in _registry().migrations if item.version == VERSION)


def _executable_lines(sql: str) -> list[str]:
    """Строки SQL без пустых строк и комментариев (для проверки порядка)."""
    return [
        line.strip()
        for line in sql.splitlines()
        if line.strip() and not line.strip().startswith("--")
    ]


def test_migration_is_registered_and_uses_org_key() -> None:
    """Файл объявляет org-ключ с NULLS NOT DISTINCT и не трогает транзакции."""
    assert VERSION in _registry().versions
    sql = _migration().sql.lower()
    assert "unique nulls not distinct (chat_id, org_id, day, verdict)" in sql
    assert LEGACY_TABLE in sql
    for forbidden in ("concurrently", "vacuum", "schema_migrations"):
        assert forbidden not in sql


def test_baseline_keeps_old_pk_for_migrator() -> None:
    """``schema.sql`` не меняется: свежий baseline тоже проходит через 004."""
    schema = read_schema().lower()
    assert "primary key (chat_id, day, verdict)" in schema
    assert CONSTRAINT.lower() not in schema


def test_migration_locks_stats_daily_first() -> None:
    """Lock берётся до снимка/очистки/смены ключа — иначе возможна запись старого строки."""
    lines = _executable_lines(_migration().sql)
    assert lines[0] == "LOCK TABLE stats_daily IN ACCESS EXCLUSIVE MODE;"
    body = "\n".join(lines)
    lock = body.index("LOCK TABLE stats_daily IN ACCESS EXCLUSIVE MODE")
    assert lock < body.index(f"CREATE TABLE IF NOT EXISTS {LEGACY_TABLE}")
    assert lock < body.index("DELETE FROM stats_daily")
    assert lock < body.index("ALTER TABLE stats_daily")


@pytest_asyncio.fixture
async def isolated() -> AsyncIterator[Any]:
    """Соединение в одноразовой схеме с baseline и без версионных миграций."""
    conn = await asyncpg.connect(PG_DSN, command_timeout=COMMAND_TIMEOUT)
    schema = f"shield_rollup_probe_{uuid.uuid4().hex[:12]}"
    quoted = f'"{schema}"'
    try:
        await conn.execute(f"CREATE SCHEMA {quoted}")
        await conn.execute(f"SET search_path TO {quoted}")
        await apply_schema(conn)
        yield conn
    finally:
        try:
            await conn.execute("RESET search_path")
            await conn.execute(f"DROP SCHEMA IF EXISTS {quoted} CASCADE")
        finally:
            await conn.close()


async def _make_legacy_stats_daily(conn: Any) -> None:
    """Привести ``stats_daily`` к сетке до 004 и положить «смешанные» агрегаты.

    Baseline может быть уже новой формы (если ``schema.sql`` когда-то накатывали
    изменённым), поэтому обе constraint-формы удаляются условно, а старый PK
    добавляется явно.
    """
    await conn.execute(f"ALTER TABLE stats_daily DROP CONSTRAINT IF EXISTS {CONSTRAINT}")
    await conn.execute("ALTER TABLE stats_daily DROP CONSTRAINT IF EXISTS stats_daily_pkey")
    await conn.execute(
        "ALTER TABLE stats_daily ADD CONSTRAINT stats_daily_pkey"
        " PRIMARY KEY (chat_id, day, verdict)"
    )
    await conn.execute(
        """
        INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt) VALUES
            (10, 501, $1::date, 'block', 7),
            (10, 502, $1::date, 'allow', 3)
        """,
        DAY,
    )


async def _constraint_def(conn: Any) -> str:
    value = await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = 'stats_daily'::regclass AND conname = $1",
        CONSTRAINT,
    )
    assert value is not None
    return str(value).upper()


async def _backup_rows(conn: Any) -> list[tuple[int, int | None, Any, str, int]]:
    rows = await conn.fetch(
        f"SELECT chat_id, org_id, day, verdict, cnt FROM {LEGACY_TABLE}"
        " ORDER BY chat_id, day, verdict"
    )
    return [
        (
            int(row["chat_id"]),
            None if row["org_id"] is None else int(row["org_id"]),
            row["day"],
            str(row["verdict"]),
            int(row["cnt"]),
        )
        for row in rows
    ]


@requires_pg
async def test_legacy_rows_are_quarantined_and_replaced_with_org_key(isolated: Any) -> None:
    """Старые агрегаты не выдаются за верные: снимок в legacy-таблице, рабочая — пуста."""
    conn = isolated
    await _make_legacy_stats_daily(conn)
    registry = _registry()

    result = await apply_registry(conn, registry)

    assert result.applied == registry.versions
    assert await conn.fetchval("SELECT count(*) FROM stats_daily") == 0
    assert await _backup_rows(conn) == [
        (10, 501, DAY, "block", 7),
        (10, 502, DAY, "allow", 3),
    ]
    assert "NULLS NOT DISTINCT" in await _constraint_def(conn)
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM pg_constraint"
            " WHERE conrelid = 'stats_daily'::regclass AND contype = 'p'"
        )
        == 0
    )

    # Повторная миграция — no-op: карантин не перезаписывается.
    again = await apply_registry(conn, registry)
    assert again.applied == ()
    assert await _backup_rows(conn) == [
        (10, 501, DAY, "block", 7),
        (10, 502, DAY, "allow", 3),
    ]


@requires_pg
async def test_new_key_splits_orgs_and_deduplicates_unassigned(isolated: Any) -> None:
    """Одна и та же четвёрка с разными org — разные строки; два NULL — дубль."""
    conn = isolated
    await apply_registry(conn, _registry())

    await conn.execute(
        "INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt) VALUES"
        " (20, 501, $1::date, 'block', 1), (20, 502, $1::date, 'block', 2),"
        " (20, NULL, $1::date, 'block', 3)",
        DAY,
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt)"
            " VALUES (20, NULL, $1::date, 'block', 4)",
            DAY,
        )

    rows = await conn.fetch("SELECT org_id, cnt FROM stats_daily ORDER BY org_id NULLS FIRST")
    assert [(row["org_id"], row["cnt"]) for row in rows] == [(None, 3), (501, 1), (502, 2)]


@requires_pg
async def test_rollup_works_on_migrated_legacy_schema(isolated: Any) -> None:
    """После апгрейда новый роллап пишет отдельные строки организаций и идемпотентен."""
    conn = isolated
    await _make_legacy_stats_daily(conn)
    await apply_registry(conn, _registry())

    start, _end = day_bounds(DAY)
    await conn.execute(
        "INSERT INTO events (chat_id, org_id, verdict, created_at) VALUES"
        " (30, 501, 'block', $1::bigint), (30, 501, 'block', $2::bigint),"
        " (30, 502, 'block', $3::bigint), (30, NULL, 'block', $4::bigint)",
        start + 1,
        start + 2,
        start + 3,
        start + 4,
    )

    first = await rollup_day(conn, day=DAY)
    snapshot = await conn.fetch("SELECT org_id, cnt FROM stats_daily ORDER BY org_id NULLS FIRST")
    second = await rollup_day(conn, day=DAY)

    assert (first, second) == (3, 3)
    assert [(row["org_id"], row["cnt"]) for row in snapshot] == [
        (None, 1),
        (501, 2),
        (502, 1),
    ]
    assert [
        (row["org_id"], row["cnt"])
        for row in await conn.fetch(
            "SELECT org_id, cnt FROM stats_daily ORDER BY org_id NULLS FIRST"
        )
    ] == [(None, 1), (501, 2), (502, 1)]


@requires_pg
async def test_fresh_baseline_upgrades_without_quarantine(isolated: Any) -> None:
    """Пустой baseline со старым PK: миграция меняет ключ и не создаёт legacy."""
    conn = isolated

    result = await apply_registry(conn, _registry())

    assert VERSION in result.applied
    assert await conn.fetchval(f"SELECT to_regclass('{LEGACY_TABLE}')::text") is None
    assert "NULLS NOT DISTINCT" in await _constraint_def(conn)
