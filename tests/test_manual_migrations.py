"""Миграции 003 и 004 на базе, созданной старой версией (001 + 002)."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.repositories import Repositories

CHAT_ID = -1001
NOW = 1_000_000
DAY = 86400


@pytest_asyncio.fixture
async def old_db(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """БД с применёнными 001 и 002 и данными, как у работающего бота."""
    old_dir = tmp_path / "old_migrations"
    old_dir.mkdir()
    for name in ("001_init.sql", "002_pending_deletes.sql"):
        shutil.copy(MIGRATIONS_DIR / name, old_dir / name)

    conn = await connect(tmp_path / "old.db")
    assert await init_db(conn, old_dir) == ["001_init", "002_pending_deletes"]

    repos = Repositories.from_connection(conn)
    await repos.chats.get_or_create(CHAT_ID, title="Старый чат", now=NOW)
    await repos.chats.update(CHAT_ID, max_warnings=5, mute_duration=1800, now=NOW)
    await repos.whitelist.add(CHAT_ID, 7, added_by=1, reason="свой", now=NOW)
    await repos.warnings.add(CHAT_ID, 8, rule_id="spam", reason="старый варн", now=NOW)
    await repos.events.add(
        CHAT_ID, verdict="block", user_id=8, score=80, action="delete+warn", now=NOW
    )
    await repos.pending_deletes.add(CHAT_ID, 55, delete_at=NOW + 60, now=NOW)
    try:
        yield conn
    finally:
        await conn.close()


async def columns(conn: aiosqlite.Connection, table: str) -> dict[str, aiosqlite.Row]:
    async with conn.execute(f"PRAGMA table_info({table})") as cur:
        return {row["name"]: row for row in await cur.fetchall()}


async def tables(conn: aiosqlite.Connection) -> set[str]:
    async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        return {row["name"] for row in await cur.fetchall()}


async def test_old_schema_has_none_of_the_new_objects(old_db: aiosqlite.Connection) -> None:
    assert not {"seen_users", "punishments"} & await tables(old_db)
    assert "limit_action" not in await columns(old_db, "chats")


async def test_upgrade_applies_remaining_migrations(old_db: aiosqlite.Connection) -> None:
    applied = await init_db(old_db)

    assert applied[:2] == ["003_manual_moderation", "004_warn_settings"]
    assert applied == sorted(path.stem for path in MIGRATIONS_DIR.glob("*.sql"))[2:]
    assert {"seen_users", "punishments"} <= await tables(old_db)
    chat_columns = await columns(old_db, "chats")
    assert chat_columns["limit_action"]["notnull"] == 0
    assert chat_columns["limit_duration"]["notnull"] == 1
    assert await init_db(old_db) == []


async def test_upgrade_keeps_existing_data(old_db: aiosqlite.Connection) -> None:
    await init_db(old_db)
    repos = Repositories.from_connection(old_db)

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.title, chat.max_warnings, chat.mute_duration) == ("Старый чат", 5, 1800)
    # Новые поля у старых чатов — «поведение по умолчанию».
    assert (chat.limit_action, chat.limit_duration) == (None, 0)

    assert await repos.whitelist.is_whitelisted(CHAT_ID, 7)
    assert await repos.warnings.count_active(CHAT_ID, 8, now=NOW) == 1
    [event] = await repos.events.recent(chat_id=CHAT_ID)
    assert (event.action, event.user_id) == ("delete+warn", 8)
    assert [p.message_id for p in await repos.pending_deletes.list_all()] == [55]


async def test_upgraded_chat_works_with_new_features(old_db: aiosqlite.Connection) -> None:
    await init_db(old_db)
    repos = Repositories.from_connection(old_db)

    updated = await repos.chats.update(CHAT_ID, limit_action="ban", limit_duration=DAY, now=NOW)
    assert updated is not None
    assert (updated.limit_action, updated.limit_duration) == ("ban", DAY)
    reset = await repos.chats.update(CHAT_ID, limit_action=None, limit_duration=0, now=NOW)
    assert reset is not None and reset.limit_action is None

    await repos.seen_users.touch(CHAT_ID, 8, username="Bob", full_name="Боб", now=NOW)
    found = await repos.seen_users.find_by_username(CHAT_ID, "bob")
    assert found is not None and found.user_id == 8
    punishment_id = await repos.punishments.add(
        CHAT_ID, 8, "mute", source="manual", until=NOW + 60, moderator_id=1, now=NOW
    )
    record = await repos.punishments.get(punishment_id)
    assert record is not None and record.revoked_at is None


@pytest.mark.parametrize("value", ["warn", "none", "MUTE", ""])
async def test_limit_action_check_constraint(old_db: aiosqlite.Connection, value: str) -> None:
    await init_db(old_db)

    with pytest.raises(sqlite3.IntegrityError):
        await old_db.execute("UPDATE chats SET limit_action = ?", (value,))


async def test_limit_duration_cannot_be_negative(old_db: aiosqlite.Connection) -> None:
    await init_db(old_db)

    with pytest.raises(sqlite3.IntegrityError):
        await old_db.execute("UPDATE chats SET limit_duration = -1")


async def test_punishments_constraints(old_db: aiosqlite.Connection) -> None:
    await init_db(old_db)
    sql = (
        "INSERT INTO punishments(chat_id, user_id, kind, source, created_at) VALUES (1, 2, ?, ?, 3)"
    )

    await old_db.execute(sql, ("mute", "auto"))
    await old_db.execute(sql, ("warn", "manual"))
    with pytest.raises(sqlite3.IntegrityError):
        await old_db.execute(sql, ("timeout", "manual"))
    with pytest.raises(sqlite3.IntegrityError):
        await old_db.execute(sql, ("mute", "bot"))


async def test_deleting_event_keeps_punishment(old_db: aiosqlite.Connection) -> None:
    await init_db(old_db)
    repos = Repositories.from_connection(old_db)
    [event] = await repos.events.recent(chat_id=CHAT_ID)
    punishment_id = await repos.punishments.add(
        CHAT_ID, 8, "ban", source="manual", event_id=event.id, now=NOW
    )

    await old_db.execute("DELETE FROM events WHERE id = ?", (event.id,))
    await old_db.commit()

    record = await repos.punishments.get(punishment_id)
    assert record is not None and record.event_id is None


async def test_upgrade_is_safe_when_columns_already_exist(old_db: aiosqlite.Connection) -> None:
    """БД восстановлена из копии: колонки 004 есть, записи в schema_migrations нет."""
    await old_db.execute("ALTER TABLE chats ADD COLUMN limit_action TEXT")
    await old_db.commit()

    applied = await init_db(old_db)

    assert "004_warn_settings" in applied
    assert "limit_duration" in await columns(old_db, "chats")
    repos = Repositories.from_connection(old_db)
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.max_warnings == 5


async def test_003_is_idempotent_on_a_copy_with_tables(old_db: aiosqlite.Connection) -> None:
    script = (MIGRATIONS_DIR / "003_manual_moderation.sql").read_text(encoding="utf-8")
    await old_db.executescript(script)
    await old_db.execute(
        "INSERT INTO seen_users(chat_id, user_id, username, full_name, first_seen, last_seen) "
        "VALUES (?, 9, 'kept', 'Остался', 1, 1)",
        (CHAT_ID,),
    )
    await old_db.commit()

    assert "003_manual_moderation" in await init_db(old_db)

    repos = Repositories.from_connection(old_db)
    assert (await repos.seen_users.get(CHAT_ID, 9)) is not None
