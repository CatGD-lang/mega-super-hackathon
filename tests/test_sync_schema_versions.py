"""Тесты реестра версий и PG-runner-а явных миграций (``app/db/schema/versions.py``).

Основная часть — на фейковом соединении (без сервера): проверяются чистая
логика плана, отказы по истории, транзакционное применение, снятие лока.
PG-тесты выполняются на живой БД из ``SHIELD_PG_DSN`` и без DSN скипаются;
они работают только в собственной временной схеме.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.db.schema.versions import (
    LEGACY_SCHEMA_VERSION,
    LOCK_CLASSID,
    ApplyResult,
    HistoryError,
    LedgerError,
    LedgerRow,
    Migration,
    MigrationRegistry,
    ValidationError,
    apply_registry,
    checksum_sql,
    ensure_ledger,
    load_migrations,
    lock_key,
    plan,
    plan_status,
    read_ledger,
    version_number,
)
from tests.pg_support import PG_DSN, available

pg_only = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")

SQL_A = "CREATE TABLE IF NOT EXISTS sv_probe_a (id BIGINT PRIMARY KEY);"
SQL_B = (
    "CREATE TABLE IF NOT EXISTS sv_probe_b (id BIGINT PRIMARY KEY);\n"
    "CREATE INDEX ON sv_probe_b (id);"
)


def _migration(version: str, sql: str = SQL_A) -> Migration:
    return Migration(version=version, sql=sql)


def _registry(count: int = 2) -> MigrationRegistry:
    """Реестр из ``count`` миграций вида ``001_probe_a``, ``002_probe_b``…"""
    items = []
    for index in range(1, count + 1):
        suffix = "ab"[index - 1] if index <= 2 else f"x{index}"
        sql = SQL_A if index == 1 else SQL_B
        items.append(Migration(version=f"{index:03d}_probe_{suffix}", sql=sql))
    return MigrationRegistry(tuple(items))


class _FakeTransaction:
    """Транзакция фейка: откат возвращает учёт и записанные DDL к снимку."""

    def __init__(self, session: FakeSession) -> None:
        self._session = session
        self._snapshot: tuple[Any, ...] | None = None

    async def __aenter__(self) -> FakeSession:
        self._snapshot = self._session.snapshot()
        self._session.depth += 1
        return self._session

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._session.depth -= 1
        if exc_type is not None and self._snapshot is not None:
            self._session.restore(self._snapshot)
        return False


class FakeSession:
    """Мини-двойник соединения asyncpg: ровно те запросы, что делает runner."""

    def __init__(
        self,
        *,
        schema: str = "probe",
        ledger_exists: bool = False,
        columns: tuple[str, ...] = ("version", "applied_at", "checksum"),
        rows: list[dict[str, Any]] | None = None,
        fail_marker: str = "boom",
    ) -> None:
        self.schema = schema
        self.ledger_exists = ledger_exists
        self.columns = columns
        self.rows: list[dict[str, Any]] = list(rows or [])
        self.fail_marker = fail_marker
        self.depth = 0
        self.held_locks: set[tuple[int, int]] = set()
        self.statements: list[tuple[str, int]] = []
        self.migration_sqls: list[str] = []

    def snapshot(self) -> tuple[Any, ...]:
        return (self.ledger_exists, list(self.rows), list(self.migration_sqls))

    def restore(self, snapshot: tuple[Any, ...]) -> None:
        self.ledger_exists, self.rows, self.migration_sqls = snapshot

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    async def fetchval(self, sql: str, *params: Any) -> Any:
        text = _normalise(sql)
        if text.startswith("select current_schema()"):
            return self.schema
        if "pg_advisory_unlock" in text:
            self.held_locks.discard((params[0], params[1]))
            return True
        if "pg_advisory_lock" in text:
            self.held_locks.add((params[0], params[1]))
            return True
        if "information_schema.tables" in text:
            return 1 if self.ledger_exists else None
        raise AssertionError(f"fetchval не поддержан фейком: {text}")

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        text = _normalise(sql)
        if "information_schema.columns" in text:
            if not self.ledger_exists:
                return []
            return [{"column_name": name} for name in self.columns]
        if text.startswith("select version, applied_at, checksum"):
            if not self.ledger_exists:
                raise RuntimeError("relation schema_migrations does not exist")
            return [dict(row) for row in self.rows]
        raise AssertionError(f"fetch не поддержан фейком: {text}")

    async def execute(self, sql: str, *params: Any) -> None:
        text = _normalise(sql)
        self.statements.append((sql, self.depth))
        if "create table if not exists schema_migrations" in text:
            self.ledger_exists = True
            return
        if self.fail_marker and self.fail_marker in text:
            raise RuntimeError(f"сбой миграции: {self.fail_marker}")
        if "insert into schema_migrations" in text:
            if not self.ledger_exists:
                raise RuntimeError("relation schema_migrations does not exist")
            version = params[0]
            if any(row["version"] == version for row in self.rows):
                raise RuntimeError("duplicate key value violates unique constraint")
            self.rows.append({"version": version, "applied_at": params[1], "checksum": params[2]})
            return
        self.migration_sqls.append(sql)


def _normalise(sql: str) -> str:
    return " ".join(sql.lower().split())


# ------------------------------------------------------------------ модель -----


@pytest.mark.parametrize("version", ["001_init", "010_immunity_probe", "1000_a_b"])
def test_version_format_accepts_snake_case(version: str) -> None:
    assert version_number(version) > 0


@pytest.mark.parametrize("version", ["", "1_init", "001-Init", "001", "schema", "001_", " 001_a"])
def test_version_format_rejects_foreign(version: str) -> None:
    with pytest.raises(ValidationError):
        version_number(version)


def test_migration_rejects_bad_sql() -> None:
    for sql in ["", "   ", "SELECT 1;\x00"]:
        with pytest.raises(ValidationError):
            Migration(version="001_probe_a", sql=sql)


@pytest.mark.parametrize(
    "sql",
    [
        "BEGIN;\nSELECT 1;\nCOMMIT;",
        "CREATE TABLE t (id INT);\nROLLBACK;",
        "CREATE INDEX CONCURRENTLY idx_t ON t (id);",
        "VACUUM t;",
    ],
)
def test_migration_rejects_tx_control_and_nontx(sql: str) -> None:
    with pytest.raises(ValidationError):
        Migration(version="001_probe_a", sql=sql)


def test_checksum_is_sha256_of_sql() -> None:
    item = _migration("001_probe_a")
    assert item.checksum == checksum_sql(SQL_A)
    assert len(item.checksum) == 64


def test_registry_accepts_iterable_and_keeps_order() -> None:
    registry = MigrationRegistry([_migration("001_probe_a"), _migration("002_probe_b", SQL_B)])
    assert registry.versions == ("001_probe_a", "002_probe_b")
    assert len(registry) == 2 and registry


def test_registry_rejects_duplicates_and_reorder() -> None:
    with pytest.raises(ValidationError, match="повторяется"):
        MigrationRegistry([_migration("001_probe_a"), _migration("001_probe_a")])
    with pytest.raises(ValidationError, match="возрастать"):
        MigrationRegistry([_migration("002_probe_b", SQL_B), _migration("001_probe_a")])
    with pytest.raises(ValidationError, match="не Migration"):
        MigrationRegistry([SQL_A])  # type: ignore[list-item]


# -------------------------------------------------------------------- plan -----


def _rows(*versions: str) -> tuple[LedgerRow, ...]:
    registry = _registry(3)
    by_version = {item.version: item for item in registry.migrations}
    return tuple(
        LedgerRow(version=version, applied_at=1_700_000_000, checksum=by_version[version].checksum)
        for version in versions
    )


def test_plan_all_pending_on_empty_ledger() -> None:
    registry = _registry(2)
    result = plan(registry, ())
    assert result.applied == ()
    assert result.pending == registry.migrations
    assert result.needs_apply and result.pending_versions == registry.versions


def test_plan_returns_prefix_and_suffix() -> None:
    registry = _registry(2)
    result = plan(registry, _rows("001_probe_a"))
    assert result.applied_versions == ("001_probe_a",)
    assert result.pending_versions == ("002_probe_b",)


def test_plan_ignores_legacy_schema_row() -> None:
    registry = _registry(1)
    legacy = LedgerRow(version=LEGACY_SCHEMA_VERSION, applied_at=1, checksum="deadbeef")
    result = plan(registry, (legacy,))
    assert result.applied == ()
    assert result.pending_versions == registry.versions


def test_plan_refuses_unknown_applied_version() -> None:
    registry = _registry(1)
    stranger = LedgerRow(version="007_stranger", applied_at=1, checksum="x")
    with pytest.raises(HistoryError, match="нет в реестре"):
        plan(registry, (stranger,))


def test_plan_refuses_changed_or_missing_checksum() -> None:
    registry = _registry(1)
    changed = replace(_rows("001_probe_a")[0], checksum="f" * 64)
    with pytest.raises(HistoryError, match="изменена"):
        plan(registry, (changed,))
    empty = replace(_rows("001_probe_a")[0], checksum="")
    with pytest.raises(HistoryError, match="без checksum"):
        plan(registry, (empty,))


def test_plan_refuses_gap_and_duplicate_rows() -> None:
    registry = _registry(2)
    with pytest.raises(HistoryError, match="не является префиксом"):
        plan(registry, _rows("002_probe_b"))
    with pytest.raises(HistoryError, match="дважды"):
        plan(registry, _rows("001_probe_a") + _rows("001_probe_a"))


def test_plan_validates_types() -> None:
    with pytest.raises(ValidationError):
        plan([], ())  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        plan(_registry(1), [{"version": "001_probe_a"}])  # type: ignore[list-item]
    with pytest.raises(ValidationError, match="legacy_versions"):
        plan(_registry(1), (), legacy_versions=("001_probe_a",))


# ------------------------------------------------------------------- лок -------


def test_lock_key_is_schema_local_and_deterministic() -> None:
    first = lock_key("public")
    assert first == lock_key("public")
    assert first != lock_key("probe")
    assert first[0] == LOCK_CLASSID
    assert -(2**31) <= first[1] < 2**31
    with pytest.raises(ValidationError):
        lock_key("  ")


# ------------------------------------------------------------------ runner -----


async def test_apply_creates_ledger_applies_in_order_and_releases_lock() -> None:
    session = FakeSession()
    registry = _registry(2)
    result = await apply_registry(session, registry, now=1_700_000_000)

    assert isinstance(result, ApplyResult)
    assert result.ledger_created is True
    assert result.applied == registry.versions
    assert result.already_applied == () and result.changed
    assert [row["version"] for row in session.rows] == list(registry.versions)
    assert [row["checksum"] for row in session.rows] == [
        item.checksum for item in registry.migrations
    ]
    assert all(row["applied_at"] == 1_700_000_000 for row in session.rows)
    assert session.migration_sqls == [item.sql for item in registry.migrations]
    assert session.held_locks == set()
    # и DDL, и запись версии шли внутри транзакции
    assert session.statements and all(depth > 0 for _, depth in session.statements)


async def test_apply_twice_is_noop() -> None:
    session = FakeSession()
    registry = _registry(2)
    await apply_registry(session, registry)
    before = len(session.migration_sqls)
    second = await apply_registry(session, registry)
    assert second.applied == ()
    assert second.ledger_created is False
    assert len(session.migration_sqls) == before
    assert len(session.rows) == 2


async def test_apply_rolls_back_failed_migration_and_releases_lock() -> None:
    session = FakeSession()
    registry = MigrationRegistry(
        (
            _migration("001_probe_a"),
            _migration("002_probe_b", "CREATE TABLE sv_probe_b (id INT); boom;"),
        )
    )
    with pytest.raises(RuntimeError, match="boom"):
        await apply_registry(session, registry)

    assert [row["version"] for row in session.rows] == ["001_probe_a"]
    assert session.migration_sqls == [SQL_A]
    assert session.held_locks == set()


async def test_apply_refuses_history_before_any_ddl() -> None:
    session = FakeSession()
    registry = _registry(2)
    session.ledger_exists = True
    session.rows = [
        {"version": "002_probe_b", "applied_at": 1, "checksum": registry.migrations[1].checksum}
    ]
    with pytest.raises(HistoryError):
        await apply_registry(session, registry)
    assert session.migration_sqls == []
    assert session.held_locks == set()


async def test_apply_requires_checksum_column() -> None:
    session = FakeSession(ledger_exists=True, columns=("version", "applied_at"))
    with pytest.raises(LedgerError, match="checksum"):
        await apply_registry(session, _registry(1))
    assert session.migration_sqls == []


async def test_apply_validates_inputs() -> None:
    with pytest.raises(ValidationError):
        await apply_registry(None, _registry(1))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        await apply_registry(FakeSession(), ["001_probe_a"])  # type: ignore[arg-type]
    for bad in (0, -1, True, 1.5, "123"):
        with pytest.raises(ValidationError):
            await apply_registry(FakeSession(), _registry(1), now=bad)  # type: ignore[arg-type]


async def test_plan_status_missing_ledger_is_read_only() -> None:
    session = FakeSession()
    result = await plan_status(session, _registry(1))
    assert result.pending_versions == ("001_probe_a",)
    assert session.ledger_exists is False
    assert session.statements == []


async def test_read_and_ensure_ledger_roundtrip() -> None:
    session = FakeSession()
    assert await ensure_ledger(session) is True
    assert await ensure_ledger(session) is False
    assert await read_ledger(session) == ()


# ------------------------------------------------------------- файлы -----------


def test_load_migrations_reads_sorted_and_validates_stems(tmp_path: Path) -> None:
    (tmp_path / "010_second.sql").write_text(SQL_B, encoding="utf-8")
    (tmp_path / "002_first.sql").write_text(SQL_A, encoding="utf-8")
    items = load_migrations(tmp_path)
    assert items.versions == ("002_first", "010_second")

    (tmp_path / "bad-name.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_migrations(tmp_path)
    with pytest.raises(ValidationError, match="не найден"):
        load_migrations(tmp_path / "missing")


# ------------------------------------------------------------- PG (live) ------

PROBE_SCHEMA = "shield_sync_versions_probe"
PG_TIMEOUT = 120.0


async def _probe_connect() -> Any:
    """Соединение в собственной временной схеме (``public`` не трогаем)."""
    import asyncpg

    conn = await asyncpg.connect(PG_DSN)
    await conn.execute(f"DROP SCHEMA IF EXISTS {PROBE_SCHEMA} CASCADE")
    await conn.execute(f"CREATE SCHEMA {PROBE_SCHEMA}")
    await conn.execute(f"SET search_path TO {PROBE_SCHEMA}")
    return conn


@pytest_asyncio.fixture
async def pg_conn() -> Any:
    """Свежая схема на тест; после теста схема удаляется целиком."""
    conn = await _probe_connect()
    try:
        yield conn
    finally:
        try:
            await conn.execute(f"DROP SCHEMA IF EXISTS {PROBE_SCHEMA} CASCADE")
        finally:
            await conn.close()


async def _pg_versions(conn: Any) -> list[str]:
    rows = await conn.fetch("SELECT version FROM schema_migrations ORDER BY version")
    return [row["version"] for row in rows]


@pg_only
async def test_pg_apply_is_transactional_and_idempotent(pg_conn: Any) -> None:
    """Первый прогон пишет версии/checksum, второй — ничего не делает."""
    registry = _registry(2)
    first = await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)
    assert first.applied == registry.versions
    assert first.schema == PROBE_SCHEMA and first.ledger_created

    rows = await pg_conn.fetch(
        "SELECT version, applied_at, checksum FROM schema_migrations ORDER BY version"
    )
    assert [row["version"] for row in rows] == list(registry.versions)
    assert [row["checksum"] for row in rows] == [item.checksum for item in registry.migrations]
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") == "sv_probe_a"
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_b')::text") == "sv_probe_b"

    second = await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)
    assert second.applied == () and not second.changed
    assert await _pg_versions(pg_conn) == list(registry.versions)


@pg_only
async def test_pg_failed_migration_rolls_back_ddl_and_ledger(pg_conn: Any) -> None:
    """Ошибка во второй миграции откатывает только её, лок снимается."""
    import asyncpg

    registry = MigrationRegistry(
        (
            _migration("001_probe_a"),
            Migration(
                version="002_probe_broken",
                sql="CREATE TABLE sv_probe_broken (id INT);\nSELECT 1 / 0;",
            ),
        )
    )
    with pytest.raises(asyncpg.PostgresError):
        await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)

    assert await _pg_versions(pg_conn) == ["001_probe_a"]
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_broken')::text") is None
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") == "sv_probe_a"


@pg_only
async def test_pg_refuses_out_of_order_history_before_ddl(pg_conn: Any) -> None:
    """Применённая версия не из начала реестра — отказ до любых DDL."""
    registry = _registry(2)
    await ensure_ledger(pg_conn)
    await pg_conn.execute(
        "INSERT INTO schema_migrations (version, applied_at, checksum) VALUES ($1, $2, $3)",
        registry.versions[1],
        1,
        registry.migrations[1].checksum,
    )
    with pytest.raises(HistoryError):
        await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") is None


@pg_only
async def test_pg_legacy_schema_row_is_ignored(pg_conn: Any) -> None:
    """Строка ``version='schema'`` от baseline не мешает версиям реестра."""
    registry = _registry(1)
    await ensure_ledger(pg_conn)
    await pg_conn.execute(
        "INSERT INTO schema_migrations (version, applied_at, checksum) VALUES ($1, $2, $3)",
        LEGACY_SCHEMA_VERSION,
        1,
        "deadbeef",
    )
    result = await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)
    assert result.applied == registry.versions
    assert await _pg_versions(pg_conn) == []
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") == "sv_probe_a"


@pg_only
async def test_pg_concurrent_migrators_serialize_on_schema_lock(pg_conn: Any) -> None:
    """Два соединения в одной схеме: применяет одно, второе видит префикс."""
    import asyncpg

    other = await asyncpg.connect(PG_DSN)
    await other.execute(f"SET search_path TO {PROBE_SCHEMA}")
    try:
        registry = _registry(2)
        results = await asyncio.wait_for(
            asyncio.gather(apply_registry(pg_conn, registry), apply_registry(other, registry)),
            PG_TIMEOUT * 2,
        )
        assert sorted(len(item.applied) for item in results) == [0, 2]
        assert await _pg_versions(pg_conn) == list(registry.versions)
    finally:
        await other.close()
