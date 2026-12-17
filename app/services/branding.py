"""One visible project name for the bot and the SQLite website."""

import logging
import sqlite3

import aiosqlite

DEFAULT_NAME = "Phylax Chat Manager"
MAX_NAME_LENGTH = 64  # Telegram Bot API setMyName limit.
logger = logging.getLogger(__name__)


def normalize_name(raw: str) -> str:
    name = raw.strip()
    if not 1 <= len(name) <= MAX_NAME_LENGTH or not name.isprintable():
        raise ValueError("Project name must be printable and 1–64 characters long")
    return name


async def project_name(conn: aiosqlite.Connection | None) -> str:
    if conn is None:
        return DEFAULT_NAME
    try:
        async with conn.execute("SELECT name FROM project_branding WHERE id = 1") as cursor:
            row = await cursor.fetchone()
    except sqlite3.Error as exc:
        if str(exc) != "no such table: project_branding":
            logger.warning("Не удалось прочитать название проекта: %s", exc)
        return DEFAULT_NAME
    return str(row[0]) if row else DEFAULT_NAME


async def rename_project(conn: aiosqlite.Connection, name: str) -> None:
    name = normalize_name(name)
    async with conn.execute(
        """INSERT INTO project_branding(id, name) VALUES (1, ?)
           ON CONFLICT(id) DO UPDATE SET name = excluded.name""",
        (name,),
    ):
        pass
    await conn.commit()
