"""Подключение к SQLite и применение миграций."""

from __future__ import annotations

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
        await conn.executescript(migration.read_text(encoding="utf-8"))
        await conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, int(time.time())),
        )
        await conn.commit()
        newly_applied.append(version)

    return newly_applied
