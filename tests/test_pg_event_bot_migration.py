"""Миграция ``001_event_bot_id``: nullable ``events.bot_id`` и его партиции.

Статический тест читает сам файл миграции и работает без PostgreSQL. PG-тесты
создают собственную одноразовую схему (случайный суффикс), накатывают в неё
baseline ``db/pg/schema.sql`` и не читают/не меняют ``public``; без
``SHIELD_PG_DSN`` они скипаются, живой PG не требуется.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from app.db.pg.migrate import MIGRATIONS_DIR, apply_schema, month_bounds, month_name
from app.db.pg.moderation import PgStore
from app.db.schema.versions import apply_registry, load_migrations
from app.services.counters import read_counters
from tests.pg_support import PG_DSN, available

MIGRATION_VERSION = "001_event_bot_id"
COMMAND_TIMEOUT = 300.0

requires_pg = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")


def _registry() -> Any:
    """Реестр реальных миграций репозитория (файл ``001`` обязан быть валиден)."""
    return load_migrations(MIGRATIONS_DIR)


def _migration() -> Any:
    """Наша миграция из реестра: проверяет формат версии и транзакционность."""
    return next(item for item in _registry().migrations if item.version == MIGRATION_VERSION)


def test_migration_is_single_metadata_only_add_column() -> None:
    """Файл — ровно один ADD COLUMN без default/constraint/backfill/индекса."""
    assert MIGRATION_VERSION in _registry().versions

    sql = _migration().sql
    code = "\n".join(line.split("--", 1)[0] for line in sql.splitlines()).strip().lower()
    assert code == "alter table events add column if not exists bot_id bigint;"
    assert code.count(";") == 1
    for forbidden in (
        "default",
        "not null",
        "check",
        "update",
        "create index",
        "begin",
        "commit",
        "concurrently",
    ):
        assert forbidden not in code


async def _attributes(conn: Any, relations: list[str]) -> dict[str, dict[str, Any]]:
    """Атрибуты ``bot_id`` в указанных relations текущей схемы."""
    rows = await conn.fetch(
        """
        SELECT c.relname AS name,
               format_type(a.atttypid, a.atttypmod) AS type,
               a.attnotnull,
               a.atthasdef
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relname = ANY($1::text[])
          AND a.attname = 'bot_id'
          AND NOT a.attisdropped
        """,
        relations,
    )
    return {row["name"]: dict(row) for row in rows}


async def _relfilenode(conn: Any, name: str) -> int:
    """Физический файл партиции: при metadata-only ALTER он не меняется."""
    return await conn.fetchval(
        """
        SELECT c.relfilenode
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema() AND c.relname = $1
        """,
        name,
    )


async def _bot_id_value(conn: Any, created_at: int) -> int | None:
    return await conn.fetchval("SELECT bot_id FROM events WHERE created_at = $1", created_at)


@pytest_asyncio.fixture
async def isolated() -> AsyncIterator[Any]:
    """Соединение в одноразовой схеме с baseline и без версионных миграций."""
    conn = await asyncpg.connect(PG_DSN, command_timeout=COMMAND_TIMEOUT)
    schema = f"shield_bot_probe_{uuid.uuid4().hex[:12]}"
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


@requires_pg
async def test_event_counters_on_partition_baseline_without_bot_id(isolated: Any) -> None:
    conn = isolated
    month = month_name(2026, 12)
    start, end = month_bounds(2026, 12)
    await conn.execute(
        f"CREATE TABLE {month} PARTITION OF events FOR VALUES FROM ({start}) TO ({end})"
    )
    store = PgStore(conn)
    await store.chats.get_or_create(1, now=start)
    await conn.execute("UPDATE chats SET org_id = 42 WHERE chat_id = 1")
    monthly_id = await store.events.add(1, verdict="block", now=start)
    default_id = await store.events.add(1, verdict="review", now=start - 1)

    rows = await conn.fetch("SELECT id, tableoid::regclass::text AS partition, org_id FROM events")
    assert {row["id"]: (row["partition"], row["org_id"]) for row in rows} == {
        monthly_id: (month, 42),
        default_id: ("events_default", 42),
    }
    result = await read_counters(conn, 1)
    assert result is not None
    assert (result["org_id"], result["last_event_at"]) == (42, start)
    assert (result["events_total"], result["blocks_total"], result["reviews_open"]) == (2, 1, 1)


@requires_pg
async def test_legacy_partition_inherits_nullable_column_without_backfill(
    isolated: Any,
) -> None:
    """Старая партиция получает колонку metadata-only; легаси-строка остаётся NULL."""
    conn = isolated
    old_partition = month_name(2026, 12)
    start, end = month_bounds(2026, 12)
    await conn.execute(
        f"CREATE TABLE {old_partition} PARTITION OF events FOR VALUES FROM ({start}) TO ({end})"
    )
    legacy_at = start + 60
    await conn.execute(
        "INSERT INTO events (chat_id, verdict, created_at) VALUES (1, 'allow', $1)",
        legacy_at,
    )
    filenode_before = await _relfilenode(conn, old_partition)

    result = await apply_registry(conn, _registry())

    assert MIGRATION_VERSION in result.applied
    migration = _migration()
    checksum = await conn.fetchval(
        "SELECT checksum FROM schema_migrations WHERE version = $1", MIGRATION_VERSION
    )
    assert checksum == migration.checksum

    assert await _relfilenode(conn, old_partition) == filenode_before

    attrs = await _attributes(conn, ["events", "events_default", old_partition])
    assert set(attrs) == {"events", "events_default", old_partition}
    for attr in attrs.values():
        assert attr["type"] == "bigint"
        assert attr["attnotnull"] is False
        assert attr["atthasdef"] is False

    assert await _bot_id_value(conn, legacy_at) is None
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM events WHERE created_at = $1 AND bot_id IS NULL", legacy_at
        )
        == 1
    )

    # Ни CHECK (он бы отсканировал старые партиции), ни индекса не добавлено.
    checks = await conn.fetch(
        """
        SELECT pg_get_constraintdef(con.oid) AS definition
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relname = ANY($1::text[])
          AND con.contype = 'c'
          AND pg_get_constraintdef(con.oid) ILIKE '%bot_id%'
        """,
        list(attrs),
    )
    assert not checks
    indexes = await conn.fetch(
        """
        SELECT indexdef FROM pg_indexes
        WHERE schemaname = current_schema()
          AND tablename = ANY($1::text[])
          AND indexdef ILIKE '%bot_id%'
        """,
        list(attrs),
    )
    assert not indexes

    # Положительное значение пишется в старую и в default-партицию.
    await conn.execute(
        "INSERT INTO events (chat_id, bot_id, verdict, created_at) VALUES (2, 101, 'allow', $1)",
        legacy_at + 1,
    )
    assert await _bot_id_value(conn, legacy_at + 1) == 101
    await conn.execute(
        "INSERT INTO events (chat_id, bot_id, verdict, created_at) VALUES (3, 202, 'allow', $1)",
        1_000_000_000,
    )
    assert await _bot_id_value(conn, 1_000_000_000) == 202

    # Партиция, созданная после миграции, наследует колонку сама.
    future = month_name(2027, 1)
    future_start, future_end = month_bounds(2027, 1)
    await conn.execute(
        f"CREATE TABLE {future} PARTITION OF events "
        f"FOR VALUES FROM ({future_start}) TO ({future_end})"
    )
    future_attrs = await _attributes(conn, [future])
    assert set(future_attrs) == {future}
    assert future_attrs[future]["type"] == "bigint"
    assert future_attrs[future]["attnotnull"] is False
    await conn.execute(
        "INSERT INTO events (chat_id, bot_id, verdict, created_at) VALUES (4, 303, 'allow', $1)",
        future_start + 60,
    )
    assert await _bot_id_value(conn, future_start + 60) == 303

    again = await apply_registry(conn, _registry())
    assert again.applied == ()
    assert MIGRATION_VERSION in again.already_applied


@requires_pg
async def test_fresh_schema_gets_column_and_repeat_is_noop(isolated: Any) -> None:
    """Свежий baseline + миграция: колонка есть, версия записана, повтор — no-op."""
    conn = isolated
    registry = _registry()

    first = await apply_registry(conn, registry)
    assert MIGRATION_VERSION in first.applied

    attrs = await _attributes(conn, ["events", "events_default"])
    assert set(attrs) == {"events", "events_default"}
    for attr in attrs.values():
        assert attr["type"] == "bigint"
        assert attr["attnotnull"] is False
        assert attr["atthasdef"] is False

    second = await apply_registry(conn, registry)
    assert second.applied == ()
    assert MIGRATION_VERSION in second.already_applied
