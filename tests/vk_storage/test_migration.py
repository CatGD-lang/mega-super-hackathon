"""Disposable SQLite fixtures for the 026 → 027 shared-schema migration."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3

import pytest
import pytest_asyncio

from app.db.database import MIGRATIONS_DIR, connect, init_db

VERSION = "027_vk_scope"
VK_CHAT = -4503599627370496


async def rows(conn, sql, params=()):
    async with conn.execute(sql, params) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


async def ledger(conn):
    return await rows(conn, "SELECT version, applied_at FROM schema_migrations ORDER BY version")


@pytest.fixture
def migrations(tmp_path):
    local = tmp_path / "migrations"
    local.mkdir()
    for migration in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if migration.stem <= VERSION:
            shutil.copyfile(migration, local / migration.name)
    return local


@pytest_asyncio.fixture
async def db026(tmp_path, migrations):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for migration in sorted(migrations.glob("*.sql"))[:-1]:
        shutil.copyfile(migration, legacy / migration.name)
    conn = await connect(tmp_path / "legacy.db", busy_timeout_ms=3210)
    try:
        assert (await init_db(conn, legacy))[-1] == "026_portal_avatars"
        await conn.executescript("""
            INSERT INTO chats(chat_id, title, created_at, updated_at, added_by, org_id)
                VALUES (-1001, 'Old', 1, 2, 42, 3);
            INSERT INTO whitelist(chat_id, user_id, created_at) VALUES (-1001, 42, 4);
            INSERT INTO events(id, chat_id, message_id, user_id, verdict, created_at,
                               auto_delete_confirmed_at)
                VALUES (8, -1001, 7, 42, 'review', 5, 6);
            INSERT INTO warnings(id, chat_id, user_id, created_at) VALUES (9, -1001, 42, 5);
            INSERT INTO punishments(id, chat_id, user_id, kind, source, event_id, created_at)
                VALUES (11, -1001, 42, 'ban', 'manual', 8, 6);
            INSERT INTO incident_texts(event_id, chat_id, text, created_at)
                VALUES (8, -1001, 'Review me', 6);
            INSERT INTO pending_deletes(id, chat_id, message_id, delete_at, created_at)
                VALUES (23, -1001, 7, 90, 8);
            INSERT INTO portal_accounts(telegram_id, password_hash, created_at, email)
                VALUES (42, 'fixture-hash', 8, 'user@example.test');
            INSERT INTO portal_orgs(id, owner_telegram_id, name, created_at)
                VALUES (3, 43, 'Org', 2);
            INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) VALUES
                (3, 42, 'viewer', 8), (3, 43, 'owner', 2);
            INSERT INTO portal_profiles(telegram_id, first_name, updated_at)
                VALUES (43, 'Unregistered owner', 5);
            INSERT INTO portal_codes(code, org_id, kind, role_key, created_at, expires_at)
                VALUES ('fixture-code', 3, 'connect', 'owner', 9, 60);
            INSERT INTO portal_sessions(token, telegram_id, active_org_id, created_at, expires_at)
                VALUES ('fixture-digest', 42, 191, 8, 60);
            INSERT INTO portal_avatars(telegram_id, photo, checked_at) VALUES (42, x'0011', 17);
            INSERT INTO message_feed_groups(chat_id) VALUES (-1001);
            INSERT INTO message_feed(rowid, chat_id, message_id, org_id, created_at, text,
                                     media, media_type, media_extension, is_content_label,
                                     via_bot_username)
                VALUES (18, -1001, 7, 3, 9, 'Original', x'00FF', 'video', '.mp4', 1, 'via');
            INSERT INTO message_feed_edits(id, chat_id, message_id, org_id, created_at, text,
                                           media, media_type, revision_key, media_extension,
                                           is_content_label, via_bot_username)
                VALUES (29, -1001, 7, 3, 10, 'Edit', x'FF00', 'photo', 'r1', '.jpg', 0, 'edit_via');
            INSERT INTO feed_actions(id, org_id, chat_id, message_id, actor_telegram_id,
                                     action, status, claim_token, created_at, updated_at)
                VALUES (31, 3, -1001, 7, 42, 'pin', 'running', 'fixture-claim', 8, 9);
            UPDATE sqlite_sequence SET seq = 500
                WHERE name IN ('pending_deletes', 'message_feed_edits');
            INSERT INTO message_feed_trim VALUES (0, 18);
            UPDATE message_feed_budget SET total = 91;
        """)
        yield conn
    finally:
        await conn.close()


async def test_clean_schema_and_idempotent_runner(tmp_path, migrations):
    conn = await connect(tmp_path / "new.db", busy_timeout_ms=1234)
    try:
        assert await init_db(conn, migrations) == sorted(p.stem for p in migrations.glob("*.sql"))
        assert await rows(conn, "SELECT * FROM vk_chat_id_counter") == [(1, VK_CHAT)]
        assert await rows(conn, "PRAGMA journal_mode") == [("wal",)]
        assert await rows(conn, "PRAGMA busy_timeout") == [(1234,)]
        assert await rows(conn, "PRAGMA foreign_keys") == [(1,)]
        assert await rows(conn, "PRAGMA integrity_check") == [("ok",)]
        assert await rows(conn, "PRAGMA foreign_key_check") == []
        before = await ledger(conn)
        assert await init_db(conn, migrations) == []
        assert await ledger(conn) == before
    finally:
        await conn.close()


async def test_upgrade_preserves_ledger_rows_views_and_sequence(db026, migrations):
    db = db026
    before = await ledger(db)
    assert await init_db(db, migrations) == [VERSION]
    assert (await ledger(db))[:-1] == before
    assert await rows(db, "PRAGMA busy_timeout") == [(3210,)]
    assert await rows(db, "SELECT password_hash, platform FROM portal_accounts") == [
        ("fixture-hash", "telegram")
    ]
    assert await rows(db, "SELECT token, active_org_id, platform FROM portal_sessions") == [
        ("fixture-digest", 191, "telegram")
    ]
    assert await rows(db, "SELECT telegram_id, platform FROM portal_codes") == [(None, "telegram")]
    assert await rows(db, "SELECT photo, checked_at FROM portal_avatars") == [(b"\0\x11", 17)]
    assert await rows(db, "SELECT id, org_id, auto_delete_confirmed_at FROM events") == [
        (8, None, 6)
    ]
    assert await rows(db, "SELECT id, claim_token, platform, actor_platform FROM feed_actions") == [
        (31, "fixture-claim", "telegram", "telegram")
    ]
    assert await rows(db, "SELECT rowid, message_id FROM message_feed") == [(18, 7)]
    view_projection = "edit_id, text, media_extension, is_content_label, via_bot_username, platform"
    expected = [(0, "Original", ".mp4", 1, "via", "telegram"),
                (29, "Edit", ".jpg", 0, "edit_via", "telegram")]
    for view in ("message_feed_entries", "message_feed_list"):
        assert await rows(db, f"SELECT {view_projection} FROM {view} ORDER BY edit_id") == expected
    assert await rows(db, "SELECT media FROM message_feed_entries ORDER BY edit_id") == [
        (b"\0\xff",), (b"\xff\0",)
    ]
    assert "media" not in {row[1] for row in await rows(db, "PRAGMA table_info(message_feed_list)")}
    assert await rows(db, "SELECT * FROM message_feed_trim") == []
    assert await rows(db, "SELECT * FROM message_feed_budget") == [(1, 2, 20000, 100)]
    assert await rows(db, "SELECT seq FROM sqlite_sequence WHERE name IN (?, ?)",
                      ("message_feed_edits", "pending_deletes")) == [(500,), (500,)]
    assert await rows(db, "PRAGMA foreign_key_check") == []
    assert await init_db(db, migrations) == []


async def test_failure_after_rebuild_during_ledger_insert_rolls_back(db026, migrations):
    db = db026
    before = await ledger(db)
    schema = "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
    previous_schema = await rows(db, schema)
    await db.execute(f"""
        CREATE TEMP TRIGGER fail_ledger BEFORE INSERT ON schema_migrations
        WHEN NEW.version = '{VERSION}' AND EXISTS (
            SELECT 1 FROM sqlite_schema WHERE name = 'vk_chat_id_counter'
        )
        BEGIN
            SELECT RAISE(ABORT, 'injected ledger fault');
        END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="injected ledger fault"):
        await init_db(db, migrations)
    assert await ledger(db) == before
    assert await rows(db, schema) == previous_schema
    assert await rows(db, "SELECT total FROM message_feed_budget") == [(91,)]
    assert await rows(db, "PRAGMA foreign_keys") == [(1,)]
    assert not db.in_transaction
    await db.execute("DROP TRIGGER fail_ledger")
    assert await init_db(db, migrations) == [VERSION]
    assert await rows(db, "SELECT total FROM message_feed_budget") == [(2,)]


async def test_consistent_backup_can_upgrade_independently(db026, migrations, tmp_path):
    restored = await connect(tmp_path / "restored.db")
    try:
        await db026.backup(restored)
        before = await ledger(db026)
        assert await ledger(restored) == before
        assert await init_db(restored, migrations) == [VERSION]
        assert await ledger(db026) == before
        assert await rows(restored, "PRAGMA journal_mode") == [("wal",)]
        assert await rows(restored, "PRAGMA foreign_keys") == [(1,)]
        assert await rows(restored, "SELECT media FROM message_feed WHERE rowid = 18") == [
            (b"\0\xff",)
        ]
    finally:
        await restored.close()


async def test_checksum_guard_rolls_back_data_changes(db026, migrations):
    migration = migrations / f"{VERSION}.sql"
    with migration.open("a", encoding="utf-8") as file:
        file.write("\nUPDATE message_feed SET media = x'DEAD';\n")
    before = await ledger(db026)
    with pytest.raises(sqlite3.IntegrityError, match="row counts or checksums"):
        await init_db(db026, migrations)
    assert await ledger(db026) == before
    assert await rows(db026, "SELECT media FROM message_feed") == [(b"\0\xff",)]


async def test_transaction_control_is_not_allowed_inside_migration(db026, migrations):
    migration = migrations / f"{VERSION}.sql"
    with migration.open("a", encoding="utf-8") as file:
        file.write("\n/* bypass attempt */ COMMIT;\n")
    before = await ledger(db026)
    with pytest.raises(sqlite3.OperationalError, match="belong to the runner"):
        await init_db(db026, migrations)
    assert await ledger(db026) == before
    assert await rows(db026, "SELECT 1 FROM sqlite_schema WHERE name = 'vk_chat_id_counter'") == []


async def test_two_runners_apply_rebuild_once(db026, migrations):
    second_path = (await rows(db026, "PRAGMA database_list"))[0][2]
    second = await connect(second_path)
    try:
        applied = await asyncio.gather(init_db(db026, migrations), init_db(second, migrations))
        assert sorted(applied) == [[], [VERSION]]
        assert await rows(second, "PRAGMA foreign_keys") == [(1,)]
    finally:
        await second.close()


@pytest.mark.parametrize("bad_legacy_sql, error, message", [
    (f"UPDATE warnings SET chat_id = {VK_CHAT}", sqlite3.IntegrityError, "reserved VK range"),
    ("DROP INDEX idx_staff_chat", sqlite3.OperationalError, "schema signature mismatch"),
    ("UPDATE punishments SET chat_id = -2001", sqlite3.IntegrityError, "different chat"),
])
async def test_preflight_refuses_invalid_026(db026, migrations, bad_legacy_sql, error, message):
    await db026.execute(bad_legacy_sql)
    await db026.commit()
    before = await ledger(db026)
    with pytest.raises(error, match=message):
        await init_db(db026, migrations)
    assert await ledger(db026) == before
    assert await rows(db026, "PRAGMA foreign_keys") == [(1,)]


async def test_preflight_refuses_orphan_fk(db026, migrations):
    await db026.execute("PRAGMA foreign_keys = OFF")
    await db026.execute("UPDATE whitelist SET chat_id = -1002")
    await db026.commit()
    await db026.execute("PRAGMA foreign_keys = ON")
    before = await ledger(db026)
    with pytest.raises(sqlite3.IntegrityError, match="foreign_key_check failed"):
        await init_db(db026, migrations)
    assert await ledger(db026) == before
    assert await rows(db026, "PRAGMA foreign_keys") == [(1,)]


async def test_scoped_fk_identity_and_bare_chat_stats(db026, migrations):
    db = db026
    await init_db(db, migrations)
    vk_chat_insert = (
        "INSERT INTO chats(chat_id, platform, bot_id, native_peer_id, peer_kind, "
        "created_at, updated_at) VALUES (?, 'vk', ?, 2000000001, 'conversation', 1, 1)"
    )
    await db.execute(vk_chat_insert, (VK_CHAT, 9))
    await db.execute(vk_chat_insert, (VK_CHAT - 1, 10))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await db.execute(vk_chat_insert, (VK_CHAT - 2, 9))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        await db.execute(vk_chat_insert, (-1002, 9))
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await db.execute(
            "INSERT INTO whitelist(chat_id, user_id, platform, created_at) "
            "VALUES (-1001, 99, 'vk', 2)"
        )

    await db.execute(
        "INSERT INTO portal_accounts(telegram_id, password_hash, created_at, platform) "
        "VALUES (42, 'vk-fixture-hash', 2, 'vk')"
    )
    await db.execute(
        "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at, platform) "
        "VALUES (3, 42, 'viewer', 2, 'vk')"
    )
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await db.execute(
            "UPDATE portal_accounts SET email = 'USER@example.test' WHERE platform = 'vk'"
        )
    await db.execute(
        "INSERT INTO portal_avatars(telegram_id, photo, checked_at, platform) "
        "VALUES (42, x'01', 2, 'vk')"
    )
    await db.execute("DELETE FROM portal_accounts WHERE platform = 'vk' AND telegram_id = 42")
    assert await rows(db, "SELECT platform FROM portal_avatars") == [("telegram",)]

    event_insert = (
        "INSERT INTO events(chat_id, message_id, user_id, verdict, created_at, platform) "
        "VALUES (?, 7, 42, 'review', 2, ?)"
    )
    warning_insert = (
        "INSERT INTO warnings(chat_id, user_id, created_at, platform) VALUES (?, 42, 2, ?)"
    )
    for sql in (event_insert, warning_insert):
        await db.execute(sql, (VK_CHAT, "vk"))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            await db.execute(sql, (-1001, "vk"))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            await db.execute(sql, (VK_CHAT, "telegram"))
    for table in ("events", "warnings"):
        assert await rows(db, f"SELECT count(*) FROM {table} WHERE chat_id = -1001") == [(1,)]

    with pytest.raises(sqlite3.IntegrityError, match="punishment event scope mismatch"):
        await db.execute("UPDATE punishments SET chat_id = -1002 WHERE id = 11")
    with pytest.raises(sqlite3.IntegrityError, match="punishment event scope mismatch"):
        await db.execute("UPDATE events SET chat_id = -1002 WHERE id = 8")
    await db.execute("DELETE FROM events WHERE id = 8")
    assert await rows(db, "SELECT event_id FROM punishments WHERE id = 11") == [(None,)]
    assert await rows(db, "SELECT event_id FROM incident_texts") == []
    await db.execute("DELETE FROM chats WHERE chat_id = -1001")
    assert await rows(db, "SELECT chat_id FROM whitelist") == []
    assert await rows(db, "SELECT chat_id FROM message_feed_groups") == []
    assert await rows(db, "SELECT chat_id FROM warnings WHERE id = 9") == [(-1001,)]


async def test_scoped_query_plans(db026, migrations):
    await init_db(db026, migrations)
    for index, sql in (
        ("idx_feed_actions_queue", """
            SELECT id FROM feed_actions WHERE platform = 'vk' AND bot_id = 9 AND status = 'queued'
            ORDER BY created_at, id LIMIT 10
        """),
        ("idx_events_chat_created", """
            SELECT id FROM events WHERE platform = 'telegram' AND chat_id = -1001
            AND created_at >= 1 ORDER BY created_at DESC LIMIT 10
        """),
    ):
        details = await rows(db026, f"EXPLAIN QUERY PLAN {sql}")
        assert any(index in row[3] for row in details), details


async def test_vk_message_dedup_never_uses_bare_cmid(db026, migrations):
    db = db026
    await init_db(db, migrations)
    pending = (
        "INSERT INTO pending_deletes(platform, bot_id, chat_id, message_id, delete_at, created_at) "
        "VALUES ('vk', ?, ?, 7, 45, 9)"
    )
    await db.execute(pending, (9, VK_CHAT))
    await db.execute(pending, (10, VK_CHAT - 1))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await db.execute(pending, (9, VK_CHAT))
    for pair in ((None, VK_CHAT), (9, -1001)):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            await db.execute(pending, pair)
    assert await rows(db, "SELECT platform, count(*) FROM pending_deletes GROUP BY platform") == [
        ("telegram", 1), ("vk", 2)
    ]

    revision = (
        "INSERT INTO message_feed_edits(platform, chat_id, message_id, org_id, created_at, "
        "revision_key, provider_revision) VALUES ('vk', ?, 7, ?, ?, 'r1', 'V1')"
    )
    await db.execute(revision, (VK_CHAT, 3, 10))
    await db.execute(revision, (VK_CHAT - 1, 4, 10))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        await db.execute(revision, (VK_CHAT, 4, 11))
    assert await rows(db, "SELECT total FROM message_feed_budget") == [(4,)]
