"""Metadata, SQL builder and repository pilots (``app/db/schema``).

Three kinds of proof, in this order:

1. SQLite: the generated DDL reproduces ``migrations/006_immunity.sql`` and the
   CRUD primitives roundtrip through a *real* database;
2. PostgreSQL: SQL text only (no server, execution is gated by
   ``Dialect.executable``);
3. extensibility: a second, test-local description registers and works without
   touching production tables.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import asyncpg
import pytest

from app.db.contract.errors import Conflict
from app.db.database import MIGRATIONS_DIR, _split_statements, connect, init_db
from app.db.pg.moderation import FilterFacet, ImmunityFacet
from app.db.repositories import ChatRepository, FilterRepository
from app.db.schema import (
    CHAT_FILTERS,
    IMMUNITIES,
    IMMUNITIES_CRUD,
    PG,
    REGISTRY,
    SQLITE,
    Column,
    Crud,
    CrudSpec,
    Index,
    Ref,
    Registry,
    Scalar,
    SchemaError,
    Table,
    quote,
)

PATH = {"chat_id": 1, "user_id": 2}


async def _table_info(conn: aiosqlite.Connection, name: str) -> list[tuple[Any, ...]]:
    async with conn.execute(f"PRAGMA table_info({quote(name)})") as cursor:
        rows = await cursor.fetchall()
    return [tuple(row) for row in rows]


async def _schema_shape(conn: aiosqlite.Connection, name: str) -> dict[str, Any]:
    async with conn.execute(f"PRAGMA index_list({quote(name)})") as cursor:
        indexes = [tuple(row) for row in await cursor.fetchall()]
    async with conn.execute(f"PRAGMA foreign_key_list({quote(name)})") as cursor:
        fks = [tuple(row) for row in await cursor.fetchall()]
    return {
        "columns": await _table_info(conn, name),
        "indexes": indexes,
        "foreign_keys": fks,
    }


def _statements(table: Table) -> list[str]:
    return SQLITE.ddl(table)


async def _reference(tmp_path: Path) -> aiosqlite.Connection:
    """Database built from the real migration file."""
    conn = await connect(tmp_path / "reference.db")
    script = (MIGRATIONS_DIR / "006_immunity.sql").read_text(encoding="utf-8")
    for statement in _split_statements(script):
        await conn.execute(statement)
    await conn.commit()
    return conn


async def _generated(tmp_path: Path) -> aiosqlite.Connection:
    """Database built only from the manifest."""
    conn = await connect(tmp_path / "generated.db")
    for statement in _statements(IMMUNITIES):
        assert sqlite3.complete_statement(statement), statement
        await conn.execute(statement)
    await conn.commit()
    return conn


async def test_sqlite_ddl_reproduces_migration(tmp_path: Path) -> None:
    reference = await _reference(tmp_path)
    generated = await _generated(tmp_path)
    try:
        expected = await _schema_shape(reference, "immunities")
        actual = await _schema_shape(generated, "immunities")
    finally:
        await reference.close()
        await generated.close()
    assert actual["columns"] == expected["columns"]
    assert [index[1:] for index in actual["indexes"]] == [
        index[1:] for index in expected["indexes"]
    ]
    assert actual["foreign_keys"] == expected["foreign_keys"]


async def test_sqlite_crud_roundtrip(tmp_path: Path) -> None:
    conn = await _generated(tmp_path)
    crud = Crud(IMMUNITIES_CRUD, dialect=SQLITE)
    try:
        assert await crud.get(conn, PATH) is None
        await crud.upsert(
            conn, {**PATH, "until": 1_700_000_500, "granted_by": 9}, now=1_700_000_000
        )
        await conn.commit()

        row = await crud.get(conn, PATH)
        assert row is not None
        assert row["chat_id"] == PATH["chat_id"] and row["user_id"] == PATH["user_id"]
        assert row["until"] == 1_700_000_500
        assert row["granted_by"] == 9
        assert row["created_at"] == 1_700_000_000

        # Второй upsert перезаписывает строку и обновляет инжектированный created_at.
        await crud.upsert(conn, {**PATH, "until": 1_800_000_000}, now=1_700_000_100)
        await conn.commit()
        row = await crud.get(conn, PATH)
        assert row is not None and row["until"] == 1_800_000_000
        assert row["granted_by"] is None
        assert row["created_at"] == 1_700_000_100

        # purge: всё, что истекло до cutoff, удаляется; живое остаётся.
        other = {"chat_id": 1, "user_id": 3}
        await crud.upsert(conn, {**other, "until": 1_700_000_200}, now=1_700_000_000)
        await conn.commit()
        assert await crud.purge(conn, "until", cutoff=1_700_000_300) == 1
        await conn.commit()
        assert await crud.get(conn, other) is None
        assert await crud.delete(conn, PATH) is True
        assert await crud.delete(conn, PATH) is False
    finally:
        await conn.close()


async def test_values_are_bound_not_interpolated(tmp_path: Path) -> None:
    conn = await _generated(tmp_path)
    crud = Crud(IMMUNITIES_CRUD, dialect=SQLITE)
    hostile = "'; DROP TABLE immunities; --"
    try:
        await crud.upsert(conn, {**PATH, "until": 1}, now=1)
        await conn.commit()
        assert (await crud.get(conn, PATH)) is not None
        statement = crud.get_sql(PATH)
        assert hostile not in statement.sql
        assert statement.params == (1, 2)
    finally:
        await conn.close()


async def test_full_composite_key_is_enforced() -> None:
    crud = Crud(IMMUNITIES_CRUD, dialect=SQLITE)
    with pytest.raises(SchemaError, match="полным"):
        crud.get_sql({"chat_id": 1})
    with pytest.raises(SchemaError, match="полным"):
        crud.get_sql({"chat_id": 1, "user_id": 2, "until": 3})
    with pytest.raises(SchemaError, match="неизвестные колонки"):
        crud.upsert_sql({**PATH, "until": 1, "dropped": 1})


def test_pg_ddl_text_matches_schema_sql() -> None:
    ddl = PG.ddl(IMMUNITIES)
    create_table, create_index = ddl
    assert create_table.startswith('CREATE TABLE IF NOT EXISTS "immunities" (')
    assert '"chat_id" BIGINT NOT NULL' in create_table
    assert '"granted_by" BIGINT' in create_table
    assert "INTEGER" not in create_table
    assert 'PRIMARY KEY ("chat_id", "user_id")' in create_table
    assert create_index == (
        'CREATE INDEX IF NOT EXISTS "idx_immunities_until" ON "immunities" ("until");'
    )
    assert SQLITE.ddl(IMMUNITIES)[0].count("INTEGER") == 5


def test_pg_crud_sql_uses_dollar_placeholders() -> None:
    crud = Crud(IMMUNITIES_CRUD, dialect=PG)
    get = crud.get_sql(PATH)
    assert 'WHERE "chat_id" = $1 AND "user_id" = $2' in get.sql
    assert get.params == (1, 2)

    upsert = crud.upsert_sql({**PATH, "until": 4_000, "granted_by": None}, now=100)
    assert upsert.sql.startswith(
        'INSERT INTO "immunities" ("chat_id", "user_id", "until", "granted_by", "created_at")'
    )
    assert "VALUES ($1, $2, $3, $4, $5)" in upsert.sql
    assert (
        'ON CONFLICT ("chat_id", "user_id") DO UPDATE SET "until" = excluded."until"' in upsert.sql
    )
    assert upsert.params == (1, 2, 4_000, None, 100)

    delete = crud.delete_sql(PATH)
    assert delete.sql == 'DELETE FROM "immunities" WHERE "chat_id" = $1 AND "user_id" = $2'
    purge = crud.purge_sql("until", cutoff=999)
    assert purge.sql == 'DELETE FROM "immunities" WHERE "until" <= $1'
    assert purge.params == (999,)


def test_pg_execution_is_fail_closed() -> None:
    assert PG.executable is False and SQLITE.executable is True


async def test_pg_driver_calls_are_refused() -> None:
    crud = Crud(IMMUNITIES_CRUD, dialect=PG)

    class _NoConn:
        def __getattr__(self, item: str) -> Any:  # pragma: no cover - не вызывается
            raise AssertionError(f"драйвер не должен вызываться: {item}")

    calls = (
        crud.get(_NoConn(), PATH),
        crud.upsert(_NoConn(), {**PATH, "until": 1}),
        crud.delete(_NoConn(), PATH),
        crud.purge(_NoConn(), "until", cutoff=1),
    )
    for call in calls:
        with pytest.raises(SchemaError, match="выполнение не подключено"):
            await call


# ------------------------------------------------- расширяемость (в тесте) ---
# Вторая простая таблица объявлена здесь и только здесь: прод-манифест
# (``REGISTRY``) не трогается, а пилот доказывает, что новое описание - это
# данные, а не правки движка.
DEMO_NOTES = Table(
    name="demo_notes",
    columns=(
        Column("note_id", Scalar.INT, nullable=False, pk=1),
        Column("chat_id", Scalar.INT, nullable=False),
        Column("kind", Scalar.TEXT, nullable=False, default="note", enum=("note", "pin")),
        Column("body", Scalar.TEXT),
        Column("weight", Scalar.REAL, nullable=False, default=1),
        Column("pinned", Scalar.BOOL, nullable=False, default=False),
        Column("options", Scalar.JSON, nullable=False),
        Column("created_at", Scalar.EPOCH, nullable=False),
    ),
    indexes=(
        Index("idx_demo_notes_chat", ("chat_id", "created_at")),
        Index("idx_demo_notes_pinned", ("chat_id",), where="pinned = 1"),
    ),
)

DEMO_CRUD = CrudSpec(
    table=DEMO_NOTES,
    fields=("chat_id", "kind", "body", "weight", "pinned", "options", "created_at"),
    now_fields=("created_at",),
    json_fields=("options",),
)


def test_second_description_is_data_only() -> None:
    registry = Registry(DEMO_NOTES)
    assert registry.names == ("demo_notes",)
    assert "demo_notes" not in REGISTRY

    sqlite_ddl = SQLITE.ddl(DEMO_NOTES)
    assert '"pinned" INTEGER NOT NULL DEFAULT 0 CHECK ("pinned" IN (0, 1))' in sqlite_ddl[0]
    assert "\"kind\" TEXT NOT NULL DEFAULT 'note'" in sqlite_ddl[0]
    assert "CHECK (\"kind\" IN ('note', 'pin'))" in sqlite_ddl[0]
    assert '"weight" REAL NOT NULL DEFAULT 1' in sqlite_ddl[0]
    assert 'CREATE INDEX IF NOT EXISTS "idx_demo_notes_chat" ON "demo_notes"' in sqlite_ddl[1]
    assert sqlite_ddl[1].endswith('("chat_id", "created_at");')
    assert sqlite_ddl[2] == (
        'CREATE INDEX IF NOT EXISTS "idx_demo_notes_pinned" ON "demo_notes" ("chat_id") '
        "WHERE pinned = 1;"
    )

    pg_ddl = PG.ddl(DEMO_NOTES)
    assert '"weight" DOUBLE PRECISION NOT NULL DEFAULT 1' in pg_ddl[0]
    assert '"pinned" BOOLEAN NOT NULL DEFAULT false' in pg_ddl[0]
    assert "\"options\" JSONB NOT NULL DEFAULT '{}'::jsonb" in pg_ddl[0]
    assert pg_ddl[2] == sqlite_ddl[2]


async def test_second_description_sqlite_roundtrip(tmp_path: Path) -> None:
    conn = await connect(tmp_path / "demo.db")
    crud = Crud(DEMO_CRUD, dialect=SQLITE)
    try:
        for statement in SQLITE.ddl(DEMO_NOTES):
            await conn.execute(statement)
        await crud.upsert(
            conn,
            {"note_id": 7, "chat_id": -5, "options": {"tags": ["a"]}},
            now=1_000,
        )
        await conn.commit()
        row = await crud.get(conn, {"note_id": 7})
        assert row is not None
        assert row["kind"] == "note" and row["weight"] == 1.0 and row["pinned"] == 0
        assert row["options"] == {"tags": ["a"]}
        assert row["created_at"] == 1_000

        # CHECK'ы из манифеста реально в базе.
        with pytest.raises(sqlite3.IntegrityError):
            await conn.execute(
                'INSERT INTO "demo_notes" '
                '("note_id", "chat_id", "kind", "options", "created_at") '
                "VALUES (?, ?, ?, ?, ?)",
                (8, 0, "bogus", "{}", 1),
            )
        await conn.rollback()
    finally:
        await conn.close()


# ---------------------------------------------------------- fail-closed ---
SCOPED = Table(
    name="scoped_notes",
    columns=(
        Column("note_id", Scalar.INT, nullable=False, pk=1),
        Column("org_id", Scalar.INT, nullable=False),
        Column("body", Scalar.TEXT),
    ),
    scope_column="org_id",
)


def test_scoped_table_gets_no_generic_crud() -> None:
    spec = CrudSpec(table=SCOPED, fields=("body",))
    with pytest.raises(SchemaError, match="tenant scope"):
        Crud(spec, dialect=SQLITE)
    with pytest.raises(SchemaError, match="tenant scope"):
        Crud(spec, dialect=PG)


def test_registry_and_names_are_validated() -> None:
    registry = Registry(DEMO_NOTES)
    with pytest.raises(SchemaError, match="уже зарегистрирована"):
        registry.register(DEMO_NOTES)
    with pytest.raises(SchemaError, match="неизвестная таблица"):
        registry.get("missing")
    with pytest.raises(SchemaError, match="недопустимый идентификатор"):
        Table(name="Demo Notes", columns=IMMUNITIES.columns)
    with pytest.raises(SchemaError, match="неизвестная колонка"):
        IMMUNITIES.column("org_id")
    with pytest.raises(SchemaError, match="неизвестная колонка"):
        Table(
            name="idx_bad_table",
            columns=IMMUNITIES.columns,
            indexes=(Index("idx_bad", ("expires_at",)),),
        )
    with pytest.raises(SchemaError, match="дважды"):
        Table(name="dup", columns=(IMMUNITIES.columns[0], IMMUNITIES.columns[0]))
    with pytest.raises(SchemaError, match="PRIMARY KEY"):
        Table(
            name="bad_pk",
            columns=(
                Column("a", Scalar.INT, nullable=False, pk=1),
                Column("b", Scalar.INT, nullable=False, pk=3),
            ),
        )


def test_crud_payload_rules() -> None:
    crud = Crud(IMMUNITIES_CRUD, dialect=SQLITE)
    with pytest.raises(SchemaError, match="обязательная колонка"):
        crud.upsert_sql(PATH)  # until не передан
    with pytest.raises(SchemaError, match="инжектируется"):
        crud.upsert_sql({**PATH, "until": 1, "created_at": 1})
    with pytest.raises(SchemaError, match="purge допустим только для EPOCH"):
        crud.purge_sql("granted_by", cutoff=1)
    with pytest.raises(SchemaError, match="неизвестная колонка"):
        crud.purge_sql("body", cutoff=1)
    statement = crud.upsert_sql({**PATH, "until": 1}, now=42)
    assert statement.params == (1, 2, 1, None, 42)


async def test_upsert_is_idempotent_on_repeat(tmp_path: Path) -> None:
    conn = await _generated(tmp_path)
    crud = Crud(IMMUNITIES_CRUD, dialect=SQLITE)
    try:
        await crud.upsert(conn, {**PATH, "until": 10, "granted_by": 5}, now=7)
        await crud.upsert(conn, {**PATH, "until": 10, "granted_by": 5}, now=7)
        await conn.commit()
        async with conn.execute('SELECT COUNT(*) FROM "immunities"') as cursor:
            row = await cursor.fetchone()
        assert row is not None and row[0] == 1
    finally:
        await conn.close()


# --------------------------- PG-фасет без сервера: SQL/параметры на месте ---
class _FakePgConn:
    """Запоминает вызовы и отдаёт заранее заданный ответ (сервер не нужен)."""

    def __init__(self, *, row: Any = None, scalar: Any = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.row = row
        self.scalar = scalar

    def transaction(self) -> Any:
        class _Transaction:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        return _Transaction()

    async def execute(self, sql: str, *params: Any) -> str:
        self.calls.append((sql, params))
        return "OK"

    async def fetchrow(self, sql: str, *params: Any) -> Any:
        self.calls.append((sql, params))
        if isinstance(self.row, Exception):
            raise self.row
        return self.row

    async def fetch(self, sql: str, *params: Any) -> list[Any]:
        self.calls.append((sql, params))
        return [self.row] if self.row is not None else []

    async def fetchval(self, sql: str, *params: Any) -> Any:
        self.calls.append((sql, params))
        return self.scalar


class _FakeStore:
    """Минимальный ``PgStore``-совместимый держатель соединения."""

    def __init__(self, conn: _FakePgConn) -> None:
        self.conn = conn

    def connection(self) -> Any:
        conn = self.conn

        class _Connection:
            async def __aenter__(self) -> _FakePgConn:
                return conn

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        return _Connection()


async def test_pg_facet_wiring_uses_builder_sql() -> None:
    conn = _FakePgConn(
        row={"chat_id": 1, "user_id": 2, "until": 500, "granted_by": None, "created_at": 100}
    )
    facet = ImmunityFacet(_FakeStore(conn))

    await facet.grant(1, 2, until=500, now=100)
    assert conn.calls[0] == ('DELETE FROM "immunities" WHERE "until" <= $1', (100,))
    insert_sql, insert_params = conn.calls[1]
    assert insert_sql.startswith(
        'INSERT INTO "immunities" ("chat_id", "user_id", "until", "granted_by", "created_at")'
    )
    assert (
        'ON CONFLICT ("chat_id", "user_id") DO UPDATE SET "until" = excluded."until"' in insert_sql
    )
    assert insert_params == (1, 2, 500, None, 100)

    conn.calls.clear()
    assert await facet.until(1, 2, now=400) == 500
    select_sql, select_params = conn.calls[0]
    assert 'WHERE "chat_id" = $1 AND "user_id" = $2' in select_sql
    assert select_params == (1, 2)
    assert await facet.until(1, 2, now=500) is None

    conn.calls.clear()
    conn.scalar = None
    assert await facet.revoke(1, 2) is False
    assert conn.calls[0][0].endswith('WHERE "chat_id" = $1 AND "user_id" = $2 RETURNING 1')

    conn.calls.clear()
    conn.scalar = 2
    assert await facet.purge_expired(now=100) == 2
    purge_sql, purge_params = conn.calls[0]
    assert purge_sql.startswith('WITH purged AS (DELETE FROM "immunities"')
    assert purge_sql.endswith("RETURNING 1) SELECT COUNT(*) FROM purged")


def test_chat_filter_ref_validation() -> None:
    with pytest.raises(SchemaError, match="идентификатор"):
        Ref("chats\n", ("chat_id",), ("chat_id",))
    with pytest.raises(SchemaError, match="несовпадающие колонки"):
        Ref("chats", ("chat_id",), ())
    with pytest.raises(SchemaError, match="ON DELETE"):
        Ref("chats", ("chat_id",), ("chat_id",), on_delete="INVALID")
    with pytest.raises(SchemaError, match="неизвестная колонка внешнего ключа"):
        Table("child", CHAT_FILTERS.columns, refs=(Ref("chats", ("missing",), ("chat_id",)),))


async def test_chat_filter_sqlite_ddl_matches_migration(tmp_path: Path) -> None:
    assert REGISTRY.get("chat_filters") is CHAT_FILTERS
    script = (MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8")
    chats, filters = _split_statements(script)[:2]
    shapes = []
    for name, ddl in (("reference", filters), ("generated", SQLITE.create_table(CHAT_FILTERS))):
        conn = await connect(tmp_path / f"{name}.db")
        try:
            await conn.execute(chats)
            await conn.execute(ddl)
            shapes.append(await _schema_shape(conn, "chat_filters"))
            await conn.execute(
                "INSERT INTO chats(chat_id, created_at, updated_at) VALUES (1, 0, 0)"
            )
            await conn.execute("INSERT INTO chat_filters(chat_id, detector) VALUES (1, 'a')")
            await conn.commit()
            for assignment in ("enabled = 2", "weight = -1", "threshold = 101"):
                with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                    await conn.execute(f"UPDATE chat_filters SET {assignment}")
        finally:
            await conn.close()
    assert shapes[0] == shapes[1]


async def test_chat_filter_sqlite_repository_preserves_behavior(tmp_path: Path) -> None:
    conn = await connect(tmp_path / "filters.db")
    try:
        await init_db(conn)
        chats = ChatRepository(conn)
        filters = FilterRepository(conn)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await filters.upsert(1, "z")
        await conn.rollback()
        await chats.get_or_create(1)
        await chats.get_or_create(2)
        with pytest.raises(TypeError, match="словарём"):
            await filters.upsert(1, "z", options=[])

        options = {"я": "значение", "a": {"x": [1, False]}}
        created = await filters.upsert(
            1, "z", enabled=False, weight=2.5, threshold=100, options=options
        )
        assert await filters.get(1, "z") == created
        assert (created.enabled, created.weight, created.threshold, created.options) == (
            False,
            2.5,
            100,
            options,
        )
        async with conn.execute("SELECT enabled, options_json FROM chat_filters") as cursor:
            assert tuple(await cursor.fetchone()) == (
                0,
                '{"a": {"x": [1, false]}, "я": "значение"}',
            )
        await filters.upsert(2, "z")
        await filters.upsert(1, "a")
        updated = await filters.upsert(1, "z", options={"new": []})
        assert (updated.enabled, updated.weight, updated.threshold, updated.options) == (
            True,
            1.0,
            None,
            {"new": []},
        )
        assert [item.detector for item in await filters.list(1)] == ["a", "z"]
        assert await filters.delete(1, "a") is True
        assert await filters.delete(1, "a") is False
        await conn.execute("DELETE FROM chats WHERE chat_id = 1")
        await conn.commit()
        assert await filters.list(1) == []
        assert await filters.get(2, "z") is not None
    finally:
        await conn.close()


def test_chat_filter_pg_ddl() -> None:
    ddl = PG.create_table(CHAT_FILTERS)
    assert '"enabled" BOOLEAN NOT NULL DEFAULT true' in ddl
    assert '"weight" DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (weight >= 0)' in ddl
    assert '"threshold" INTEGER CHECK (threshold IS NULL OR threshold BETWEEN 0 AND 100)' in ddl
    assert "\"options_json\" JSONB NOT NULL DEFAULT '{}'::jsonb" in ddl
    assert 'PRIMARY KEY ("chat_id", "detector")' in ddl
    assert 'FOREIGN KEY ("chat_id") REFERENCES "chats" ("chat_id") ON DELETE CASCADE' in ddl


async def test_chat_filter_pg_facet_sql_and_params() -> None:
    detector = "custom ' detector"
    payload = '{"a": [true], "z": "тест"}'
    conn = _FakePgConn(
        row={
            "chat_id": -5,
            "detector": detector,
            "enabled": False,
            "weight": 2.0,
            "threshold": None,
            "options_json": payload,
        },
        scalar=1,
    )
    facet = FilterFacet(_FakeStore(conn))
    dto = await facet.upsert(
        -5, detector, enabled=False, weight=2, options={"z": "тест", "a": [True]}
    )
    sql, params = conn.calls[-1]
    assert detector not in sql
    assert params == (-5, detector, False, 2.0, None, payload)
    assert params[2] is False and type(params[3]) is float
    assert "VALUES ($1, $2, $3, $4, $5, $6::jsonb)" in sql
    assert 'ON CONFLICT ("chat_id", "detector") DO UPDATE SET' in sql
    assert '"options_json" = excluded."options_json"' in sql
    assert sql.endswith('"options_json"::text AS "options_json"')
    assert dto.enabled is False and dto.options == {"a": [True], "z": "тест"}
    assert await facet.get(-5, detector) == dto
    sql, params = conn.calls[-1]
    assert '"options_json"::text AS "options_json"' in sql
    assert sql.endswith('WHERE "chat_id" = $1 AND "detector" = $2')
    assert params == (-5, detector)
    assert await facet.list(-5) == [dto]
    assert conn.calls[-1][0].endswith("WHERE chat_id = $1 ORDER BY detector")
    assert conn.calls[-1][1] == (-5,)
    assert await facet.delete(-5, detector) is True
    assert conn.calls[-1] == (
        'DELETE FROM "chat_filters" WHERE "chat_id" = $1 AND "detector" = $2 RETURNING 1',
        (-5, detector),
    )
    conn.scalar = conn.row = None
    assert await facet.get(-5, detector) is None
    assert await facet.delete(-5, detector) is False
    with pytest.raises(TypeError, match="словарём"):
        await facet.upsert(-5, detector, options=[])
    conn.row = asyncpg.ForeignKeyViolationError("missing chat")
    with pytest.raises(Conflict, match="missing chat"):
        await facet.upsert(-5, detector)
    assert conn.calls[-1][1] == (-5, detector, True, 1.0, None, "{}")
