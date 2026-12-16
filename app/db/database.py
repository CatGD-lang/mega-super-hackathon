"""Подключение к SQLite и применение миграций."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from functools import lru_cache
from pathlib import Path

import aiosqlite

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "bot.db"
_VK_SCOPE_VERSION = "027_vk_scope"
_VK_CHAT_RANGE = (-9007199254740991, -4503599627370496)
_SQL_PREFIX = re.compile(r"(?:\s+|--[^\n]*|/\*.*?\*/)*([a-z]+)", re.I | re.S)
_REBUILT_TABLES = frozenset({
    "chats", "chat_filters", "whitelist", "pending_deletes", "seen_users", "staff",
    "chat_rules", "immunities", "lockdowns", "incident_texts", "portal_accounts",
    "portal_members", "portal_profiles", "portal_avatars", "chat_roles", "rating_settings",
    "rating_first_joins", "message_feed_groups", "message_feed", "message_feed_edits",
})


async def connect(
    db_path: Path | str = DEFAULT_DB_PATH,
    busy_timeout_ms: int = 5000,
) -> aiosqlite.Connection:
    """Открыть соединение с нужными PRAGMA.

    WAL позволяет читать во время записи, busy_timeout убирает мгновенные
    `database is locked` при параллельных апдейтах.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode = WAL")
    await conn.execute("PRAGMA foreign_keys = ON")
    await conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    await conn.commit()
    return conn


def _split_statements(script: str) -> list[str]:
    """Разбить SQL-скрипт на выражения (учитывает ``;`` внутри строк и комментариев)."""
    statements: list[str] = []
    start = 0
    for semicolon in re.finditer(";", script):
        end = semicolon.end()
        if sqlite3.complete_statement(script[start:end]):
            statements.append(script[start:end])
            start = end
    if script[start:].strip():
        statements.append(script[start:])
    return statements


_SCHEMA_SQL = "SELECT type, name, tbl_name, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"


@lru_cache(maxsize=1)
def _legacy_schema() -> tuple[set[str], dict[tuple[str, str], tuple[str, str]]]:
    """Независимый эталон 026 из неизменённых канонических миграций."""
    reference = sqlite3.connect(":memory:")
    try:
        versions = set()
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name[:3] >= "027":
                break
            reference.executescript(path.read_text(encoding="utf-8"))
            versions.add(path.stem)
        return versions, {
            (kind, name): (table, sql) for kind, name, table, sql in reference.execute(_SCHEMA_SQL)
        }
    finally:
        reference.close()


async def _verify_database(conn: aiosqlite.Connection) -> None:
    async with conn.execute("PRAGMA foreign_key_check") as cursor:
        if await cursor.fetchone() is not None:
            raise sqlite3.IntegrityError("Migration foreign_key_check failed")
    async with conn.execute("PRAGMA integrity_check") as cursor:
        if [row[0] for row in await cursor.fetchall()] != ["ok"]:
            raise sqlite3.IntegrityError("Migration integrity_check failed")


async def _legacy_columns(conn: aiosqlite.Connection) -> dict[str, tuple[str, ...]]:
    versions, expected = _legacy_schema()
    async with conn.execute("SELECT version FROM schema_migrations") as cursor:
        if {row[0] for row in await cursor.fetchall()} != versions:
            raise sqlite3.OperationalError("027 requires the complete 026 migration ledger")
    async with conn.execute(_SCHEMA_SQL) as cursor:
        actual = {(kind, name): (table, sql) for kind, name, table, sql in await cursor.fetchall()}
    for key, definition in expected.items():
        if actual.get(key) != definition:
            raise sqlite3.OperationalError(f"026 schema signature mismatch: {key[1]}")
    for key, (table, _) in actual.items():
        if table in _REBUILT_TABLES and key not in expected:
            raise sqlite3.OperationalError(f"Unexpected 026 object on rebuilt table: {key[1]}")

    columns = {}
    for kind, table in expected:
        if kind != "table" or table in {"message_feed_budget", "message_feed_trim"}:
            continue
        async with conn.execute(f'PRAGMA table_info("{table}")') as cursor:
            columns[table] = tuple(row[1] for row in await cursor.fetchall())
        if "chat_id" in columns[table]:
            async with conn.execute(
                f'SELECT 1 FROM "{table}" WHERE chat_id BETWEEN ? AND ? LIMIT 1',
                _VK_CHAT_RANGE,
            ) as cursor:
                if await cursor.fetchone() is not None:
                    raise sqlite3.IntegrityError(f"Legacy chat_id in reserved VK range: {table}")
    await _verify_database(conn)
    async with conn.execute(
        "SELECT 1 FROM punishments p JOIN events e ON e.id = p.event_id "
        "WHERE p.chat_id != e.chat_id LIMIT 1"
    ) as cursor:
        if await cursor.fetchone() is not None:
            raise sqlite3.IntegrityError("Legacy punishment has an event from a different chat")
    return columns


async def _fingerprints(
    conn: aiosqlite.Connection, columns: dict[str, tuple[str, ...]]
) -> dict[str, tuple[int, bytes]]:
    """Сверить старые значения (в т.ч. BLOB/NULL), не собирая всю таблицу в RAM."""
    result = {}
    for table, names in columns.items():
        projection = ", ".join(f'"{name}"' for name in names)
        checksum = hashlib.sha256()
        count = 0
        async with conn.execute(f'SELECT {projection} FROM "{table}" ORDER BY rowid') as cursor:
            while rows := await cursor.fetchmany(1 if table.startswith("message_feed") else 128):
                for row in rows:
                    count += 1
                    for value in row:
                        if isinstance(value, bytes):
                            checksum.update(b"blob:")
                            checksum.update(hashlib.sha256(value).digest())
                        else:
                            checksum.update(repr(value).encode("utf-8"))
                        checksum.update(b"\0")
        result[table] = count, checksum.digest()
    return result


async def _run_script(conn: aiosqlite.Connection, version: str, script: str) -> bool:
    """Применить DDL и отметку ledger атомарно под одним write lock."""
    rebuild = version == _VK_SCOPE_VERSION
    foreign_keys = 0
    if rebuild:
        async with conn.execute("PRAGMA foreign_keys") as cursor:
            foreign_keys = (await cursor.fetchone())[0]
    try:
        if rebuild:
            await conn.execute("PRAGMA foreign_keys = OFF")
        await conn.execute("BEGIN IMMEDIATE")
        # Другой старт мог применить версию, пока это соединение ждало lock.
        async with conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
        ) as cursor:
            applied = await cursor.fetchone() is not None
        if applied:
            await conn.rollback()
            return False
        if rebuild:
            columns = await _legacy_columns(conn)
            before = await _fingerprints(conn, columns)
        for statement in _split_statements(script):
            prefix = _SQL_PREFIX.match(statement)
            if prefix and prefix[1].upper() in {
                "BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE", "PRAGMA",
            }:
                raise sqlite3.OperationalError(
                    "Transaction control and PRAGMAs belong to the runner"
                )
            try:
                await conn.execute(statement)
            except sqlite3.OperationalError as exc:
                # Поддержка ранее восстановленных частичных 001…026; с 027 строго.
                if (
                    version[:3] >= "027"
                    or "duplicate column name:" not in str(exc)
                    or not re.search(r"\bALTER TABLE\b.+\bADD COLUMN\b", statement, re.I | re.S)
                ):
                    raise
        if rebuild:
            await _verify_database(conn)
            if await _fingerprints(conn, columns) != before:
                raise sqlite3.IntegrityError("027 changed legacy row counts or checksums")
        await conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, int(time.time())),
        )
        await conn.commit()
        return True
    except BaseException:
        await conn.rollback()
        raise
    finally:
        if rebuild:
            await conn.execute(f"PRAGMA foreign_keys = {foreign_keys}")


async def init_db(
    conn: aiosqlite.Connection,
    migrations_dir: Path | str = MIGRATIONS_DIR,
) -> list[str]:
    """Применить ещё не применённые миграции. Повторный вызов безопасен.

    Возвращает список версий, применённых в этом вызове.
    """
    if conn.in_transaction:
        raise sqlite3.OperationalError("init_db requires a dedicated, idle connection")
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    TEXT PRIMARY KEY,
            applied_at INTEGER NOT NULL
        )
        """
    )
    await conn.commit()

    async with conn.execute("SELECT version FROM schema_migrations") as cursor:
        applied = {row[0] for row in await cursor.fetchall()}

    newly_applied: list[str] = []
    for migration in sorted(Path(migrations_dir).glob("*.sql")):
        version = migration.stem
        if version in applied:
            continue
        if await _run_script(conn, version, migration.read_text(encoding="utf-8")):
            newly_applied.append(version)

    return newly_applied
