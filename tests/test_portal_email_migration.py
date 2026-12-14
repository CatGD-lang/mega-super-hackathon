"""Миграции email аккаунта сайта: SQLite ``014_portal_email`` и PG ``005_portal_email``.

Статические тесты читают сами файлы миграций и работают без PostgreSQL; PG-тест
создаёт одноразовую схему (как ``test_pg_event_bot_migration.py``), накатывает
baseline и реестр версий и не трогает ``public``. Без ``SHIELD_PG_DSN`` PG-часть
скипается.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite
import asyncpg
import pytest
import pytest_asyncio

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.pg.migrate import MIGRATIONS_DIR as PG_MIGRATIONS_DIR
from app.db.pg.migrate import apply_schema
from app.db.schema.versions import apply_registry, load_migrations
from app.services import portal
from tests.pg_support import PG_DSN, available

SQLITE_VERSION = "014_portal_email"
PG_VERSION = "005_portal_email"
COMMAND_TIMEOUT = 300.0
ROOT = Path(__file__).resolve().parents[1]

requires_pg = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")


# ------------------------------------------------------------- статические --


def _pg_migration() -> Any:
    registry = load_migrations(PG_MIGRATIONS_DIR)
    return next(item for item in registry.migrations if item.version == PG_VERSION)


def test_pg_migration_005_is_registered_and_transactional() -> None:
    """PG-миграция: ADD COLUMN IF NOT EXISTS + unique index on lower(email)."""
    registry = load_migrations(PG_MIGRATIONS_DIR)
    assert PG_VERSION in registry.versions
    sql = _pg_migration().sql
    code = "\n".join(line.split("--", 1)[0] for line in sql.splitlines()).strip().lower()
    assert "alter table portal_accounts add column if not exists email text" in code
    assert (
        "create unique index if not exists idx_portal_accounts_email"
        " on portal_accounts (lower(email))" in code
    )
    for forbidden in ("begin", "commit", "concurrently", "vacuum", "not null", "default"):
        assert forbidden not in code


def test_pg_migration_005_documents_prefix_limitation() -> None:
    """Префиксное ограничение (004 в другой ветке) и совпадение номера с inbox описаны явно."""
    sql = _pg_migration().sql
    assert "004_stats_daily_org_scope" in sql
    assert "prefix" in sql.lower()
    assert "005_update_inbox.sql" in sql
    ledger_source = (ROOT / "app" / "db" / "schema" / "versions.py").read_text(encoding="utf-8")
    assert "история не является префиксом реестра" in ledger_source


def test_sqlite_migration_014_file_is_present_and_idempotent_friendly() -> None:
    """SQLite-миграция: nullable email и UNIQUE-индекс по lower(email)."""
    assert (MIGRATIONS_DIR / f"{SQLITE_VERSION}.sql").is_file()
    sql = (MIGRATIONS_DIR / f"{SQLITE_VERSION}.sql").read_text(encoding="utf-8")
    code = "\n".join(line.split("--", 1)[0] for line in sql.splitlines()).lower()
    assert "alter table portal_accounts add column email text" in code
    assert "create unique index if not exists idx_portal_accounts_email" in code
    assert "on portal_accounts(lower(email))" in code


async def test_sqlite_014_adds_email_and_keeps_legacy_rows(tmp_path: Path) -> None:
    """БД без email: 014 добавляет nullable-колонку, старый аккаунт входит по ID.

    Уникальность по email ниже регистра (индекс на lower(email)) и много NULL
    для старых аккаунтов не сталкиваются.
    """
    path = tmp_path / "legacy.db"
    conn = await connect(path)
    try:
        await init_db(conn)
        await portal.register_account(conn, 555_000_111, "Owner@Example.com", "secret123")
        await portal.register_account(conn, 555_000_222, "member@example.com", "secret123")
        # Два «старых» аккаунта без email (NULL): индекс lower(email) не должен
        # считать их дублями друг друга.
        for legacy_id in (555_000_333, 555_000_444):
            await conn.execute(
                "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) "
                "SELECT ?, password_hash, created_at FROM portal_accounts WHERE telegram_id = ?",
                (legacy_id, 555_000_111),
            )
        await conn.commit()
    finally:
        await conn.close()

    # Переоткрываем: миграция 014 уже в ledger, повторный init_db — no-op.
    again = await connect(path)
    try:
        assert await init_db(again) == []
        async with again.execute("PRAGMA table_info(portal_accounts)") as cur:
            columns = {row["name"] for row in await cur.fetchall()}
        assert "email" in columns
        async with again.execute(
            "SELECT COUNT(*) FROM portal_accounts WHERE email IS NULL"
        ) as cur:
            row = await cur.fetchone()
        assert row[0] == 2

        assert await portal.authenticate(again, 555_000_333, "secret123") == 555_000_333
        assert await portal.get_account_email(again, 555_000_333) is None
        assert await portal.authenticate(again, "OWNER@example.com", "secret123") == 555_000_111

        # Индекс на lower(email) не даёт записать дубль в обход сервиса.
        with pytest.raises(aiosqlite.IntegrityError):
            await again.execute(
                "INSERT INTO portal_accounts(telegram_id, email, password_hash, created_at) "
                "VALUES (555_000_555, 'MEMBER@example.com', 'x', 1)"
            )
        await again.rollback()
    finally:
        await again.close()


# -------------------------------------------------------------------- PG -----


@pytest_asyncio.fixture
async def isolated() -> AsyncIterator[Any]:
    """Соединение в одноразовой схеме: baseline + все версии из реестра."""
    conn = await asyncpg.connect(PG_DSN, command_timeout=COMMAND_TIMEOUT)
    schema = f"shield_portal_email_{uuid.uuid4().hex[:12]}"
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
async def test_pg_005_adds_nullable_email_and_unique_index(isolated: Any) -> None:
    """005: колонка email nullable, индекс lower(email) уникален, NULL не конфликтуют."""
    conn = isolated
    registry = load_migrations(PG_MIGRATIONS_DIR)
    result = await apply_registry(conn, registry)
    assert PG_VERSION in result.applied

    attr = await conn.fetchrow(
        """
        SELECT format_type(a.atttypid, a.atttypmod) AS type,
               a.attnotnull, a.atthasdef
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relname = 'portal_accounts' AND a.attname = 'email' AND NOT a.attisdropped
        """
    )
    assert attr is not None
    assert attr["type"] == "text"
    assert attr["attnotnull"] is False
    assert attr["atthasdef"] is False

    index = await conn.fetchrow(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename = 'portal_accounts' AND indexname = 'idx_portal_accounts_email'"
    )
    assert index is not None
    assert "UNIQUE" in index["indexdef"]
    assert "lower(email)" in index["indexdef"]

    # Два старых аккаунта без почты (NULL) не конфликтуют.
    await conn.execute(
        "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) "
        "VALUES (1, 'h', 1), (2, 'h', 1)"
    )
    await conn.execute(
        "INSERT INTO portal_accounts(telegram_id, email, password_hash, created_at) "
        "VALUES (3, 'user@example.com', 'h', 1)"
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO portal_accounts(telegram_id, email, password_hash, created_at) "
            "VALUES (4, 'USER@example.com', 'h', 1)"
        )

    # Повторный прогон реестра — no-op для 005 (и для остальных).
    again = await apply_registry(conn, registry)
    assert PG_VERSION in again.already_applied
    assert PG_VERSION not in again.applied

    checksum = await conn.fetchval(
        "SELECT checksum FROM schema_migrations WHERE version = $1", PG_VERSION
    )
    assert checksum == _pg_migration().checksum
