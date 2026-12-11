"""Подключение к SQLite и применение миграций."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import aiosqlite

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "bot.db"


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
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


async def _run_script(conn: aiosqlite.Connection, script: str) -> None:
    """Выполнить миграцию одной транзакцией.

    ``executescript`` коммитит до и после скрипта, поэтому падение на
    середине оставляло схему наполовину применённой. Здесь все выражения
    идут по одному внутри явной транзакции: ошибка откатывает миграцию
    целиком. Уже существующие колонки (``ADD COLUMN``) не ошибка — SQLite
    не умеет ``ADD COLUMN IF NOT EXISTS``, а БД могли восстановить из копии,
    где колонка есть, без записи в ``schema_migrations``.
    """
    statements = _split_statements(script)
    await conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in statements:
            try:
                await conn.execute(statement)
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc):
                    raise
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


async def init_db(
    conn: aiosqlite.Connection,
    migrations_dir: Path | str = MIGRATIONS_DIR,
) -> list[str]:
    """Применить ещё не применённые миграции. Повторный вызов безопасен.

    Возвращает список версий, применённых в этом вызове.
    """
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
        applied = {row["version"] for row in await cursor.fetchall()}

    newly_applied: list[str] = []
    for migration in sorted(Path(migrations_dir).glob("*.sql")):
        version = migration.stem
        if version in applied:
            continue
        await _run_script(conn, migration.read_text(encoding="utf-8"))
        await conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, int(time.time())),
        )
        await conn.commit()
        newly_applied.append(version)

    return newly_applied
