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
    ConnectionStateError,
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
    """Транзакция фейка; ``break_rollback`` имитирует отмену посреди cleanup."""

    def __init__(self, session: FakeSession) -> None:
        self._session = session
        self._snapshot: tuple[Any, ...] | None = None

    async def __aenter__(self) -> FakeSession:
        self._snapshot = self._session.snapshot()
        self._session.depth += 1
        return self._session

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        session = self._session
        if exc_type is None:
            if session.stuck_dirty:
                # «Коммит» прошёл, но соединение всё ещё сообщает транзакцию.
                return False
            session.depth -= 1
            session.xact_locks.clear()
            return False
        if session.break_rollback:
            # Rollback прерван отменой: транзакция и xact-лок ещё живы.
            session.pending_rollback = self._snapshot
            return False
        session.restore(self._snapshot)  # type: ignore[arg-type]
        session.depth -= 1
        session.xact_locks.clear()
        return False


class FakeSession:
    """Мини-двойник соединения asyncpg: ровно те запросы, что делает runner."""

    def __init__(
        self,
        *,
        schema: str | None = "probe",
        ledger_exists: bool = False,
        columns: tuple[str, ...] = ("version", "applied_at", "checksum"),
        rows: list[dict[str, Any]] | None = None,
        fail_marker: str = "boom",
        break_rollback: bool = False,
        cancel_on_lock: bool = False,
        cancel_on_migration: bool = False,
        stuck_dirty: bool = False,
    ) -> None:
        self.schema = schema
        self.ledger_exists = ledger_exists
        self.columns = columns
        self.rows: list[dict[str, Any]] = list(rows or [])
        self.fail_marker = fail_marker
        self.break_rollback = break_rollback
        self.cancel_on_lock = cancel_on_lock
        self.cancel_on_migration = cancel_on_migration
        self.stuck_dirty = stuck_dirty
        self.depth = 0
        self.xact_locks: set[tuple[int, int]] = set()
        self.pending_rollback: tuple[Any, ...] | None = None
        self.terminated = False
        self.statements: list[tuple[str, int]] = []
        self.migration_sqls: list[str] = []
        self.ledger_queries: list[str] = []
        self.info_params: list[tuple[str, str]] = []
        self.tx_kwargs: list[dict[str, Any]] = []

    def is_in_transaction(self) -> bool:
        return self.depth > 0

    def terminate(self) -> None:
        """Синхронное закрытие: соединение больше не используется (как в asyncpg)."""
        self.terminated = True
        self.depth = 0
        self.pending_rollback = None
        self.xact_locks.clear()

    def snapshot(self) -> tuple[Any, ...]:
        return (self.ledger_exists, list(self.rows), list(self.migration_sqls))

    def restore(self, snapshot: tuple[Any, ...]) -> None:
        self.ledger_exists, self.rows, self.migration_sqls = snapshot

    def transaction(self, **kwargs: Any) -> _FakeTransaction:
        self.tx_kwargs.append(kwargs)
        return _FakeTransaction(self)

    async def fetchval(self, sql: str, *params: Any) -> Any:
        text = _normalise(sql)
        if text.startswith("select quote_ident(current_schema())"):
            return f'"{self.schema}"' if self.schema else None
        if text.startswith("select current_schema()"):
            return self.schema
        if "pg_advisory_xact_lock" in text:
            if self.cancel_on_lock:
                self.xact_locks.add((params[0], params[1]))
                raise asyncio.CancelledError
            self.xact_locks.add((params[0], params[1]))
            return True
        if "information_schema.tables" in text:
            self.info_params.append((params[0], params[1]))
            return 1 if self.ledger_exists and params[0] == self.schema else None
        raise AssertionError(f"fetchval не поддержан фейком: {text}")

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        text = _normalise(sql)
        if "information_schema.columns" in text:
            self.info_params.append((params[0], params[1]))
            if not self.ledger_exists or params[0] != self.schema:
                return []
            return [{"column_name": name} for name in self.columns]
        if text.startswith("select version, applied_at, checksum from"):
            self.ledger_queries.append(sql)
            if not self.ledger_exists:
                raise RuntimeError("relation schema_migrations does not exist")
            return [dict(row) for row in self.rows]
        raise AssertionError(f"fetch не поддержан фейком: {text}")

    async def execute(self, sql: str, *params: Any) -> None:
        text = _normalise(sql)
        self.statements.append((sql, self.depth))
        if text.startswith("create table if not exists") and "schema_migrations" in text:
            self.ledger_queries.append(sql)
            self.ledger_exists = True
            return
        if self.fail_marker and self.fail_marker in text:
            raise RuntimeError(f"сбой миграции: {self.fail_marker}")
        if text.startswith("insert into") and "schema_migrations" in text:
            self.ledger_queries.append(sql)
            if not self.ledger_exists:
                raise RuntimeError("relation schema_migrations does not exist")
            version = params[0]
            if any(row["version"] == version for row in self.rows):
                raise RuntimeError("duplicate key value violates unique constraint")
            self.rows.append({"version": version, "applied_at": params[1], "checksum": params[2]})
            return
        if self.cancel_on_migration and sql in {SQL_A, SQL_B}:
            raise asyncio.CancelledError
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


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT CASE WHEN 1 = 1 THEN 1 ELSE 0 END;",
        "DO $$\nBEGIN\n    PERFORM 1;\nEND\n$$;",
        "-- commit here is a comment\nSELECT 1;",
        "SELECT 'BEGIN; COMMIT;' AS note;",
        "CREATE INDEX CONCURRENTLY_x ON t (id);",
    ],
)
def test_migration_allows_tx_words_in_literals_comments_and_blocks(sql: str) -> None:
    """Слова tx-контроля внутри ``CASE``/DO-блока/строк/комментариев — не команды."""
    item = Migration(version="001_probe_a", sql=sql)
    assert item.checksum == checksum_sql(sql)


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
    assert session.xact_locks == set()
    assert session.terminated is False
    assert session.tx_kwargs == [{"isolation": "read_committed"}]
    # и DDL, и запись версии шли внутри batch-транзакции
    assert session.statements and all(depth > 0 for _, depth in session.statements)


async def test_apply_qualifies_ledger_with_current_schema() -> None:
    """Учёт читается/пишется как ``"schema".schema_migrations``, не через search_path."""
    session = FakeSession()
    await apply_registry(session, _registry(1))
    assert session.ledger_queries
    assert all('"probe".schema_migrations' in sql for sql in session.ledger_queries)
    assert session.info_params and all(
        schema == "probe" and table == "schema_migrations" for schema, table in session.info_params
    )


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


async def test_apply_batch_is_atomic_on_failure_and_releases_lock() -> None:
    """Сбой второй миграции откатывает весь batch, а лок не остаётся висеть."""
    session = FakeSession()
    registry = MigrationRegistry(
        (
            _migration("001_probe_a"),
            _migration("002_probe_b", "CREATE TABLE sv_probe_b (id INT); boom;"),
        )
    )
    with pytest.raises(RuntimeError, match="boom"):
        await apply_registry(session, registry)

    assert session.rows == []
    assert session.migration_sqls == []
    assert session.xact_locks == set()
    assert session.is_in_transaction() is False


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
    assert session.xact_locks == set()


async def test_apply_requires_checksum_column() -> None:
    session = FakeSession(ledger_exists=True, columns=("version", "applied_at"))
    with pytest.raises(LedgerError, match="checksum"):
        await apply_registry(session, _registry(1))
    assert session.migration_sqls == []


async def test_apply_refuses_caller_transaction() -> None:
    """Runner не вкладывает batch в чужую транзакцию: это ломает его атомарность."""
    session = FakeSession()
    session.depth = 1
    with pytest.raises(ValidationError, match="уже в транзакции"):
        await apply_registry(session, _registry(1))
    assert session.migration_sqls == []
    assert session.xact_locks == set()
    assert session.depth == 1


async def test_apply_refuses_unset_current_schema() -> None:
    """Пустой ``current_schema()`` — отказ, а не догадка «наверное, public»."""
    with pytest.raises(ValidationError, match="current_schema"):
        await apply_registry(FakeSession(schema=None), _registry(1))


async def test_apply_cancellation_at_lock_does_not_leak_xact_lock() -> None:
    """Отмена сразу после захвата лока: транзакция закрыта, xact-лок снят."""
    session = FakeSession(cancel_on_lock=True)
    with pytest.raises(asyncio.CancelledError):
        await apply_registry(session, _registry(1))
    assert session.xact_locks == set()
    assert session.is_in_transaction() is False
    assert session.terminated is False
    assert session.rows == []


async def test_apply_terminates_dirty_connection_keeping_primary_error() -> None:
    """Прерванный rollback оставлял транзакцию живой: теперь conn terminate()-ится."""
    session = FakeSession(break_rollback=True)
    registry = MigrationRegistry(
        (
            _migration("001_probe_a"),
            _migration("002_probe_b", "CREATE TABLE sv_probe_b (id INT); boom;"),
        )
    )
    with pytest.raises(RuntimeError, match="boom"):
        await apply_registry(session, registry)

    assert session.terminated is True
    assert session.is_in_transaction() is False
    assert session.xact_locks == set()
    assert session.pending_rollback is None


async def test_apply_cancellation_on_dirty_connection_is_reraised() -> None:
    """Отмену не глотаем и не подменяем: CancelledError летит выше, conn закрыт."""
    session = FakeSession(cancel_on_migration=True, break_rollback=True)
    with pytest.raises(asyncio.CancelledError):
        await apply_registry(session, _registry(1))

    assert session.terminated is True
    assert session.is_in_transaction() is False
    assert session.xact_locks == set()


async def test_apply_terminates_when_commit_left_transaction_open() -> None:
    """Успешный batch с «грязным» соединением не возвращает ApplyResult в пул."""
    session = FakeSession(stuck_dirty=True)
    with pytest.raises(ConnectionStateError, match="terminate"):
        await apply_registry(session, _registry(1))

    assert session.terminated is True
    assert session.xact_locks == set()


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
    rows = await conn.fetch(
        f"SELECT version FROM {PROBE_SCHEMA}.schema_migrations ORDER BY version"
    )
    return [row["version"] for row in rows]


async def _ledger_relation(conn: Any) -> str | None:
    """Учёт именно тестовой схемы: ``public.schema_migrations`` не должен подменять ответ."""
    return await conn.fetchval("SELECT to_regclass($1)::text", f"{PROBE_SCHEMA}.schema_migrations")


@pg_only
async def test_pg_apply_is_transactional_and_idempotent(pg_conn: Any) -> None:
    """Первый прогон пишет версии/checksum, второй — ничего не делает."""
    registry = _registry(2)
    first = await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)
    assert first.applied == registry.versions
    assert first.schema == PROBE_SCHEMA and first.ledger_created

    rows = await pg_conn.fetch(
        f"SELECT version, applied_at, checksum FROM {PROBE_SCHEMA}.schema_migrations"
        " ORDER BY version"
    )
    assert [row["version"] for row in rows] == list(registry.versions)
    assert [row["checksum"] for row in rows] == [item.checksum for item in registry.migrations]
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") == "sv_probe_a"
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_b')::text") == "sv_probe_b"

    second = await asyncio.wait_for(apply_registry(pg_conn, registry), PG_TIMEOUT)
    assert second.applied == () and not second.changed
    assert await _pg_versions(pg_conn) == list(registry.versions)


@pg_only
async def test_pg_failed_migration_rolls_back_whole_batch(pg_conn: Any) -> None:
    """Ошибка во второй миграции откатывает batch целиком, лок снимается."""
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

    # ledger создавался внутри batch и откатился: спрашиваем relation схемы, не search_path
    assert await _ledger_relation(pg_conn) is None
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_broken')::text") is None
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") is None
    # лок снят откатом: следующий вызов с пустым реестром не зависает
    assert (await asyncio.wait_for(apply_registry(pg_conn, _registry(1)), PG_TIMEOUT)).applied


@pg_only
async def test_pg_failed_batch_keeps_already_applied_versions(pg_conn: Any) -> None:
    """Существующий ledger: откат batch-а не стирает ранее применённые версии."""
    import asyncpg

    first = _registry(1)
    assert (await asyncio.wait_for(apply_registry(pg_conn, first), PG_TIMEOUT)).applied

    broken = MigrationRegistry(
        (
            _migration("001_probe_a", SQL_A),
            Migration(
                version="002_probe_broken",
                sql="CREATE TABLE sv_probe_broken (id INT);\nSELECT 1 / 0;",
            ),
        )
    )
    with pytest.raises(asyncpg.PostgresError):
        await asyncio.wait_for(apply_registry(pg_conn, broken), PG_TIMEOUT)

    rows = await pg_conn.fetch(
        f"SELECT version, checksum FROM {PROBE_SCHEMA}.schema_migrations ORDER BY version"
    )
    assert [row["version"] for row in rows] == ["001_probe_a"]
    assert rows[0]["checksum"] == first.migrations[0].checksum
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") == "sv_probe_a"
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_broken')::text") is None


@pg_only
async def test_pg_refuses_caller_transaction(pg_conn: Any) -> None:
    """Batch не вкладывается в чужую транзакцию: отказ до любых DDL."""
    async with pg_conn.transaction():
        with pytest.raises(ValidationError, match="уже в транзакции"):
            await apply_registry(pg_conn, _registry(1))
    assert await pg_conn.fetchval("SELECT to_regclass('sv_probe_a')::text") is None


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
    assert await _pg_versions(pg_conn) == sorted([registry.versions[0], LEGACY_SCHEMA_VERSION])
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
