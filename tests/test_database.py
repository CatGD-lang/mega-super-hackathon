"""Схема, миграции и репозитории."""

from __future__ import annotations

import sqlite3

import aiosqlite
import pytest

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.repositories import (
    ChatRepository,
    EventRepository,
    FilterRepository,
    SettingsRepository,
    WarningRepository,
    WhitelistRepository,
)


async def test_migrations_are_idempotent(db: aiosqlite.Connection) -> None:
    assert await init_db(db) == []
    async with db.execute("SELECT COUNT(*) FROM schema_migrations") as cur:
        row = await cur.fetchone()
    assert row[0] == len(list(MIGRATIONS_DIR.glob("*.sql")))


async def test_failed_migration_rolls_back_all_statements(tmp_path) -> None:
    """Падение на середине не оставляет схему наполовину применённой."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_bad.sql").write_text(
        "CREATE TABLE half(a INTEGER);\nCREATE TABLE half(a INTEGER);\n",
        encoding="utf-8",
    )
    conn = await connect(tmp_path / "atomic.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await init_db(conn, migrations)
        async with conn.execute("SELECT name FROM sqlite_master WHERE name = 'half'") as cur:
            assert await cur.fetchone() is None
        async with conn.execute("SELECT version FROM schema_migrations") as cur:
            assert await cur.fetchall() == []
    finally:
        await conn.close()


async def test_duplicate_column_migration_is_tolerated(tmp_path) -> None:
    """БД из копии могла уже иметь колонку: ``ADD COLUMN`` не должен ломать старт."""
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_dup.sql").write_text(
        "CREATE TABLE t(a INTEGER);\nALTER TABLE t ADD COLUMN a INTEGER;\n",
        encoding="utf-8",
    )
    conn = await connect(tmp_path / "dup.db")
    try:
        assert await init_db(conn, migrations) == ["001_dup"]
        async with conn.execute("PRAGMA table_info(t)") as cur:
            assert len(await cur.fetchall()) == 1
    finally:
        await conn.close()


async def test_all_tables_exist(db: aiosqlite.Connection) -> None:
    async with db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        tables = {row["name"] for row in await cur.fetchall()}
    expected = {
        "chats",
        "chat_filters",
        "whitelist",
        "warnings",
        "events",
        "settings",
        "pending_deletes",
    }
    assert expected <= tables


async def test_connection_pragmas(db: aiosqlite.Connection) -> None:
    async with db.execute("PRAGMA journal_mode") as cur:
        assert (await cur.fetchone())[0].lower() == "wal"
    async with db.execute("PRAGMA foreign_keys") as cur:
        assert (await cur.fetchone())[0] == 1


async def test_chat_crud_and_defaults(db: aiosqlite.Connection) -> None:
    chats = ChatRepository(db)
    assert await chats.get(-1001) is None

    chat = await chats.get_or_create(-1001, title="Тест", now=1000)
    assert chat.title == "Тест"
    assert chat.enabled is True
    assert chat.mode == "review"
    assert chat.review_threshold == 30
    assert chat.block_threshold == 70
    assert chat.max_warnings == 3
    assert chat.created_at == 1000

    updated = await chats.update(
        -1001, mode="auto", review_threshold=20, block_threshold=60, now=2000
    )
    assert updated is not None
    assert updated.mode == "auto"
    assert updated.block_threshold == 60
    assert updated.updated_at == 2000

    await chats.update(-1001, enabled=False)
    assert await chats.list_enabled() == []


async def test_chat_update_rejects_unknown_field(db: aiosqlite.Connection) -> None:
    chats = ChatRepository(db)
    await chats.get_or_create(-1001)
    with pytest.raises(ValueError, match="неизвестные поля"):
        await chats.update(-1001, danger=1)  # type: ignore[arg-type]


async def test_chat_filters_roundtrip(db: aiosqlite.Connection) -> None:
    chats = ChatRepository(db)
    filters = FilterRepository(db)
    await chats.get_or_create(-1001)

    created = await filters.upsert(
        -1001, "keywords", weight=1.5, threshold=40, options={"ignore_case": True}
    )
    assert created.enabled is True
    assert created.weight == 1.5
    assert created.threshold == 40
    assert created.options == {"ignore_case": True}

    updated = await filters.upsert(-1001, "keywords", enabled=False)
    assert updated.enabled is False
    assert updated.options == {}

    assert [item.detector for item in await filters.list(-1001)] == ["keywords"]
    assert await filters.delete(-1001, "keywords") is True
    assert await filters.delete(-1001, "keywords") is False


async def test_whitelist_add_remove(db: aiosqlite.Connection) -> None:
    chats = ChatRepository(db)
    whitelist = WhitelistRepository(db)
    await chats.get_or_create(-1001)

    assert await whitelist.is_whitelisted(-1001, 42) is False
    assert await whitelist.add(-1001, 42, added_by=7, reason="свой") is True
    assert await whitelist.add(-1001, 42) is False
    assert await whitelist.is_whitelisted(-1001, 42) is True

    entries = await whitelist.list(-1001)
    assert len(entries) == 1
    assert entries[0].added_by == 7
    assert await whitelist.remove(-1001, 42) is True
    assert await whitelist.is_whitelisted(-1001, 42) is False


async def test_warnings_ttl_and_revoke(db: aiosqlite.Connection) -> None:
    warnings = WarningRepository(db)

    permanent = await warnings.add(-1001, 42, reason="спам", now=1000)
    await warnings.add(-1001, 42, reason="флуд", ttl_seconds=100, now=1000)

    assert await warnings.count_active(-1001, 42, now=1050) == 2
    assert await warnings.count_active(-1001, 42, now=1100) == 1
    assert len(await warnings.list_active(-1001, 42, now=1050)) == 2

    assert await warnings.revoke(permanent, now=1060) is True
    assert await warnings.revoke(permanent, now=1060) is False
    assert await warnings.count_active(-1001, 42, now=1070) == 1

    assert await warnings.purge_expired(now=1100) == 1
    assert await warnings.count_active(-1001, 42, now=1100) == 0


async def test_warnings_reject_bad_ttl(db: aiosqlite.Connection) -> None:
    with pytest.raises(ValueError, match="ttl_seconds"):
        await WarningRepository(db).add(-1001, 42, ttl_seconds=0)


async def test_events_add_get_recent(db: aiosqlite.Connection) -> None:
    events = EventRepository(db)
    first = await events.add(
        -1001,
        verdict="block",
        message_id=10,
        user_id=42,
        score=85,
        findings=[{"rule_id": "recr_invite_link", "score": 80}],
        action="delete",
        rule_id="recr_invite_link",
        now=1000,
    )
    await events.add(-1001, verdict="allow", now=1100)
    await events.add(-1002, verdict="review", score=40, now=1200)

    event = await events.get(first)
    assert event is not None
    assert event.verdict == "block"
    assert event.findings[0]["rule_id"] == "recr_invite_link"

    recent = await events.recent(chat_id=-1001)
    assert [item.verdict for item in recent] == ["allow", "block"]
    assert len(await events.recent(limit=2)) == 2


async def test_events_validate_input(db: aiosqlite.Connection) -> None:
    events = EventRepository(db)
    with pytest.raises(ValueError, match="вердикт"):
        await events.add(-1001, verdict="maybe")
    with pytest.raises(ValueError, match="score"):
        await events.add(-1001, verdict="allow", score=101)


async def test_settings_kv(db: aiosqlite.Connection) -> None:
    settings = SettingsRepository(db)
    assert await settings.get("missing") is None
    assert await settings.get("missing", "fallback") == "fallback"

    await settings.set("timezone", "Europe/Moscow", now=1000)
    await settings.set("timezone", "UTC", now=2000)
    assert await settings.get("timezone") == "UTC"
    assert await settings.all() == {"timezone": "UTC"}
