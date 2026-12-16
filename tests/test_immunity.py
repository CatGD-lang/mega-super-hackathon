"""Иммунитет (/un): срок, учёт в модерации и миграции 005/006 на старой БД."""

from __future__ import annotations

import shutil
from pathlib import Path

import aiosqlite

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.repositories import Repositories
from app.services.immunity import IMMUNITY_SECONDS, ImmunityService
from app.services.moderation import ModerationService
from tests.test_moderation_service import (
    CHAT_ID,
    MANAGER,
    REVIEW_TEXT,
    USER_ID,
    RecordingExecutor,
    make_request,
)

NOW = 1_800_000_000


class Clock:
    def __init__(self, value: float = NOW) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


async def test_default_duration_is_five_minutes(db: aiosqlite.Connection) -> None:
    assert IMMUNITY_SECONDS == 300
    clock = Clock()
    service = ImmunityService(Repositories.from_connection(db), clock=clock)

    until = await service.grant(CHAT_ID, USER_ID, granted_by=1)

    assert until == NOW + 300
    async with db.execute(
        "SELECT until, granted_by, created_at FROM immunities WHERE chat_id = ? AND user_id = ?",
        (CHAT_ID, USER_ID),
    ) as cur:
        row = await cur.fetchone()
    assert (row["until"], row["granted_by"], row["created_at"]) == (NOW + 300, 1, NOW)


async def test_immunity_expires_exactly_at_until(db: aiosqlite.Connection) -> None:
    clock = Clock()
    service = ImmunityService(Repositories.from_connection(db), clock=clock)
    await service.grant(CHAT_ID, USER_ID)

    assert await service.is_active(CHAT_ID, USER_ID)
    clock.value = NOW + 299
    assert await service.is_active(CHAT_ID, USER_ID)
    clock.value = NOW + 300
    assert not await service.is_active(CHAT_ID, USER_ID)


async def test_immunity_is_per_chat_and_user(db: aiosqlite.Connection) -> None:
    service = ImmunityService(Repositories.from_connection(db), clock=Clock())
    await service.grant(CHAT_ID, USER_ID)

    assert not await service.is_active(CHAT_ID, USER_ID + 1)
    assert not await service.is_active(CHAT_ID - 1, USER_ID)


async def test_regrant_extends_and_purges_expired(db: aiosqlite.Connection) -> None:
    clock = Clock()
    service = ImmunityService(Repositories.from_connection(db), clock=clock)
    await service.grant(CHAT_ID, USER_ID)
    await service.grant(CHAT_ID, 99)

    clock.value = NOW + 200
    until = await service.grant(CHAT_ID, USER_ID)
    assert until == NOW + 500

    clock.value = NOW + 400
    await service.grant(CHAT_ID, 100)  # заодно удаляет протухшего 99
    async with db.execute("SELECT user_id FROM immunities ORDER BY user_id") as cur:
        users = [row["user_id"] for row in await cur.fetchall()]
    assert users == [USER_ID, 100]


async def test_mark_unmuted_revokes_only_active_mutes(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    service = ImmunityService(repos, clock=Clock())
    await repos.punishments.add(CHAT_ID, USER_ID, "mute", source="auto", until=NOW + 600, now=NOW)
    await repos.punishments.add(CHAT_ID, USER_ID, "ban", source="manual", now=NOW)

    assert await service.mark_unmuted(CHAT_ID, USER_ID) == 1
    active = await repos.punishments.list_active(CHAT_ID, USER_ID, now=NOW)
    assert [record.kind for record in active] == ["ban"]


async def test_moderation_skips_immune_user_and_resumes_after(db: aiosqlite.Connection) -> None:
    clock = Clock()
    repos = Repositories.from_connection(db)
    executor = RecordingExecutor()
    moderation = ModerationService(MANAGER, repos, executor=executor, clock=clock)
    await repos.chats.get_or_create(CHAT_ID)
    await ImmunityService(repos, clock=clock).grant(CHAT_ID, USER_ID)

    immune = await moderation.handle(make_request(REVIEW_TEXT))
    assert immune.skipped == "immune"
    assert immune.actions == ()
    assert immune.event_id is None

    # Другого участника иммунитет не защищает.
    other = await moderation.handle(make_request(REVIEW_TEXT, user_id=USER_ID + 1, message_id=101))
    assert other.skipped is None
    assert other.event_id is not None

    clock.value = NOW + IMMUNITY_SECONDS
    later = await moderation.handle(make_request(REVIEW_TEXT, message_id=102))
    assert later.skipped is None
    assert later.event_id is not None


# --- миграции 005/006 на старой БД -------------------------------------------


def _old_migrations(tmp_path: Path) -> Path:
    """Каталог только с миграциями 001 и 002: так выглядит БД до этой фазы."""
    target = tmp_path / "old_migrations"
    target.mkdir()
    for name in ("001_init.sql", "002_pending_deletes.sql"):
        shutil.copy(MIGRATIONS_DIR / name, target / name)
    return target


async def _tables(conn: aiosqlite.Connection) -> set[str]:
    async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        return {row["name"] for row in await cur.fetchall()}


async def test_migrations_005_006_upgrade_old_database(tmp_path: Path) -> None:
    conn = await connect(tmp_path / "old.db")
    try:
        assert await init_db(conn, _old_migrations(tmp_path)) == ["001_init", "002_pending_deletes"]
        tables = await _tables(conn)
        assert not {"staff", "chat_rules", "reports", "immunities"} & tables

        await conn.execute(
            "INSERT INTO chats(chat_id, title, created_at, updated_at) VALUES (?, ?, 1000, 1000)",
            (CHAT_ID, "Старый чат"),
        )
        await conn.execute(
            "INSERT INTO chat_filters(chat_id, detector, options_json) VALUES (?, 'stopwords', ?)",
            (CHAT_ID, '{"words": ["спам"]}'),
        )
        await conn.commit()

        applied = await init_db(conn)
        assert "005_staff_rules_reports" in applied
        assert "006_immunity" in applied
        assert {"staff", "chat_rules", "reports", "immunities"} <= await _tables(conn)

        # Старые данные целы, новые таблицы рабочие.
        repos = Repositories.from_connection(conn)
        chat = await repos.chats.get(CHAT_ID)
        assert chat is not None
        assert chat.title == "Старый чат"
        row = await repos.filters.get(CHAT_ID, "stopwords")
        assert row is not None
        assert row.options == {"words": ["спам"]}

        await ImmunityService(repos, clock=Clock()).grant(CHAT_ID, USER_ID)
        assert await repos.immunities.is_active(CHAT_ID, USER_ID, now=NOW)
        await conn.execute(
            "INSERT INTO chat_rules(chat_id, text, updated_at) VALUES (?, ?, ?)",
            (CHAT_ID, "Без рекламы", NOW),
        )
        await conn.commit()
        assert await init_db(conn) == []
    finally:
        await conn.close()


async def test_migrations_005_006_tolerate_existing_tables(tmp_path: Path) -> None:
    """БД из копии: таблицы уже есть, а записей о миграциях нет."""
    conn = await connect(tmp_path / "restored.db")
    try:
        await init_db(conn)
        await conn.execute(
            "INSERT INTO immunities(chat_id, user_id, until, created_at) VALUES (1, 2, 3, 4)"
        )
        await conn.execute(
            "DELETE FROM schema_migrations WHERE version IN "
            "('005_staff_rules_reports', '006_immunity')"
        )
        await conn.commit()

        assert await init_db(conn) == ["005_staff_rules_reports", "006_immunity"]
        async with conn.execute("SELECT until FROM immunities WHERE chat_id = 1") as cur:
            row = await cur.fetchone()
        assert row["until"] == 3
    finally:
        await conn.close()


async def test_chat_rules_table_rejects_empty_text(db: aiosqlite.Connection) -> None:
    try:
        await db.execute(
            "INSERT INTO chat_rules(chat_id, text, updated_at) VALUES (?, '', ?)", (CHAT_ID, NOW)
        )
    except aiosqlite.IntegrityError:
        return
    raise AssertionError("пустой текст правил должен отвергаться схемой")
