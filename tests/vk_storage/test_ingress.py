from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from shutil import copyfile

import pytest

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.vk_storage.ingress import MIN_RETENTION_SECONDS, SQLiteInbox
from app.vk.transport.events import (
    MAX_UPDATES,
    ClientCapabilities,
    Delivery,
    IncomingMessage,
    MediaRef,
    Quote,
)
from app.vk.transport.inbox import CommitResult, GapReason, PollCommit, PollCursor, PollGap


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


def delivery(key, *, group=1, peer=23):
    ref = MediaRef("link", url="https://example.test")
    event = IncomingMessage(
        bot_id=group, native_peer_id=peer, native_author_id=10, text="fixture only", cmid=1,
        reply=Quote(11, "reply", peer, 2, forwards=(Quote(12, "forward", media_refs=(ref,)),)),
        media_refs=(ref,), capabilities=ClientCapabilities(True, True, ("text",)),
        payload_json='{"a":1}',
    )
    return Delivery(str(key), peer, event)


async def test_migration_uses_main_runner(db):
    assert await init_db(db) == []
    versions = await db.execute_fetchall("SELECT version FROM schema_migrations")
    assert {"027_vk_scope", "028_vk_ingress", "029_vk_report_scope"} <= {row[0] for row in versions}
    tables = await db.execute_fetchall("SELECT name FROM sqlite_schema WHERE type='table'")
    assert {"vk_poll_cursor", "vk_inbox", "vk_operations"} <= {row[0] for row in tables}
    assert [row[0] for row in await db.execute_fetchall("PRAGMA integrity_check")] == ["ok"]
    assert await db.execute_fetchall("PRAGMA foreign_key_check") == []


async def test_migration_upgrade_from_026_preserves_existing_data(tmp_path):
    old_migrations = tmp_path / "old_migrations"
    old_migrations.mkdir()
    for migration in MIGRATIONS_DIR.glob("*.sql"):
        if migration.name[:3] <= "026":
            copyfile(migration, old_migrations / migration.name)
    path = tmp_path / "upgrade.db"
    conn = await connect(path)
    try:
        assert (await init_db(conn, old_migrations))[-1] == "026_portal_avatars"
        await conn.execute("INSERT INTO settings VALUES ('fixture', 'old', 100)")
        await conn.commit()
        assert await init_db(conn) == [
            "027_vk_scope", "028_vk_ingress", "029_vk_report_scope", "030_portal_identity_links",
            "031_vk_feed_names", "032_vk_feed_grants", "033_phylax_branding",
        ]
        assert await init_db(conn) == []
        rows = await conn.execute_fetchall("SELECT value FROM settings WHERE key='fixture'")
        assert [row[0] for row in rows] == ["old"]
        assert await conn.execute_fetchall("PRAGMA foreign_key_check") == []
    finally:
        await conn.close()
    inbox = SQLiteInbox(path)
    assert (await inbox.acquire(1, ttl_seconds=10)).epoch == 1


async def test_report_upgrade_preserves_tg_unique_and_uses_vk_event_snapshot(tmp_path):
    old_migrations = tmp_path / "prior"
    old_migrations.mkdir()
    for migration in MIGRATIONS_DIR.glob("*.sql"):
        if migration.name[:3] <= "028":
            copyfile(migration, old_migrations / migration.name)
    conn = await connect(tmp_path / "report.db")
    vk_chat = -4503599627370496
    try:
        await init_db(conn, old_migrations)
        await conn.execute(
            "INSERT INTO events(id, platform, bot_id, chat_id, org_id, message_id, user_id, "
            "verdict, score, findings_json, action, created_at) "
            "VALUES (100, 'vk', 7, ?, 19, 3, 16, 'review', 0, '[]', 'review', 10)",
            (vk_chat,),
        )
        await conn.execute("INSERT INTO reports VALUES (1, -101, 3, 15, 16, NULL, 10, 'telegram')")
        await conn.execute(
            "INSERT INTO reports VALUES (2, ?, 3, 15, 16, 100, 10, 'vk'), "
            "(3, ?, 4, 17, 16, 100, 10, 'vk'), (300, -101, 4, 15, 16, NULL, 10, 'telegram')",
            (vk_chat, vk_chat),
        )
        await conn.execute("DELETE FROM reports WHERE id=300")
        await conn.commit()
        assert await init_db(conn) == [
            "029_vk_report_scope", "030_portal_identity_links", "031_vk_feed_names", "032_vk_feed_grants",
            "033_phylax_branding",
        ]
        assert await init_db(conn) == []
        rows = await conn.execute_fetchall("SELECT id, org_id, platform FROM reports ORDER BY id")
        assert list(map(tuple, rows)) == [(1, None, "telegram"), (2, 19, "vk"), (3, None, "vk")]
        await conn.execute(
            "INSERT OR IGNORE INTO reports(chat_id, message_id, reporter_id, target_id, created_at)"
            " VALUES (-101, 3, 18, 19, 20)",
        )
        inserted = await conn.execute_fetchall(
            "INSERT INTO reports(chat_id, message_id, reporter_id, target_id, created_at) "
            "VALUES (-101, 5, 18, 19, 20) RETURNING id, platform",
        )
        assert tuple(inserted[0]) == (302, "telegram")  # OR IGNORE still consumes an ID
        assert (await conn.execute_fetchall("SELECT count(*) FROM reports"))[0][0] == 4
        assert await conn.execute_fetchall("PRAGMA foreign_key_check") == []
    finally:
        await conn.close()


async def test_competing_leases_fenced_by_epoch_expiry_and_cursor_cas(db, tmp_path):
    clock = Clock()
    a = SQLiteInbox(tmp_path / "test.db", clock=clock)
    b = SQLiteInbox(tmp_path / "test.db", clock=clock)
    leases = await asyncio.gather(a.acquire(1, ttl_seconds=3), b.acquire(1, ttl_seconds=3))
    lease, = [lease for lease in leases if lease is not None]
    other = await b.acquire(2, ttl_seconds=30)
    initial = PollCursor()
    assert (await a.poll_state(lease)).cursor == initial
    assert await a.commit(lease, PollCommit(initial, "9")) is CommitResult.COMMITTED
    c1 = (await a.poll_state(lease)).cursor
    same = PollCommit(c1, "9")
    assert await a.commit(lease, same) is CommitResult.COMMITTED
    assert await a.commit(lease, same) is CommitResult.FENCED
    c2 = (await a.poll_state(lease)).cursor
    assert await b.renew(lease, ttl_seconds=5)
    clock.now += 3
    assert await a.poll_state(lease) is not None
    clock.now += 2
    assert await a.poll_state(lease) is None
    assert not await a.renew(lease, ttl_seconds=30)
    assert await a.commit(lease, PollCommit(c2, "10")) is CommitResult.FENCED
    fresh = await b.acquire(1, ttl_seconds=30)
    assert fresh.epoch == lease.epoch + 1
    await a.release(lease)
    assert (await b.poll_state(fresh)).cursor == c2
    h = PollCommit(c2, "15", gap=GapReason.HISTORY_EXPIRED)
    assert await b.commit(fresh, h) is CommitResult.COMMITTED
    assert (await b.poll_state(fresh)).cursor == PollCursor(
        "15", 3, 0, PollGap(GapReason.HISTORY_EXPIRED, "9", "15", 3),
    )
    reset = PollCommit(h.next_cursor(), "4", gap=GapReason.SERVER_RESET)
    assert await b.commit(fresh, reset) is CommitResult.COMMITTED
    healthy = PollCommit(reset.next_cursor(), "5")
    assert await b.commit(fresh, healthy) is CommitResult.COMMITTED
    assert (await b.poll_state(fresh)).cursor == PollCursor(
        "5", 5, 1, PollGap(GapReason.SERVER_RESET, "15", "4", 4),
    )
    assert (await b.poll_state(other)).cursor == initial
    await b.release(fresh)
    assert await a.poll_state(fresh) is None
    assert (await a.acquire(1, ttl_seconds=30)).epoch == fresh.epoch + 1


async def test_fifo_scoped_claims_expire_and_are_fenced_across_restart(db, tmp_path):
    clock = Clock()
    path = tmp_path / "test.db"
    a = SQLiteInbox(path, max_active_peers=2, clock=clock)
    lease = await a.acquire(1, ttl_seconds=100)
    other = await a.acquire(2, ttl_seconds=100)
    dead = Delivery("dead", None, diagnostic="malformed_update")
    batch = (delivery("a"), dead, delivery("a"), delivery("b"), delivery("c", peer=24),
             delivery("d", peer=25))
    assert await a.commit(lease, PollCommit(PollCursor(), "1", batch)) is CommitResult.COMMITTED
    assert await a.commit(
        other, PollCommit(PollCursor(), "1", (delivery("a", group=2),)),
    ) is CommitResult.COMMITTED
    b = SQLiteInbox(path, max_active_peers=2, clock=clock)
    results = await asyncio.gather(*(store.claim(1, ttl_seconds=5) for store in (a, b, a, b)))
    head, parallel = sorted([claim for claim in results if claim], key=lambda c: c.ingest_seq)
    assert (head.delivery_key, head.ingest_seq, head.event) == ("a", 1, batch[0].event)
    assert (parallel.delivery_key, parallel.ingest_seq) == ("c", 4)
    assert not await b.finish(replace(head, peer_id=25))
    cross = await b.claim(2, ttl_seconds=5)
    assert (cross.delivery_key, cross.ingest_seq) == ("a", 1)
    assert not await a.finish(replace(head, group_id=2))
    assert await b.renew_claim(parallel, ttl_seconds=10)
    clock.now += 5
    assert not await a.finish(head)
    reclaimed = await b.claim(1, peer_id=23, ttl_seconds=5)
    assert reclaimed.ingest_seq == head.ingest_seq and reclaimed.token != head.token
    assert not await b.release_claim(head)
    assert not await b.renew_claim(head, ttl_seconds=60)
    assert await b.finish(reclaimed)
    following = await b.claim(1, peer_id=23, ttl_seconds=5)
    assert (following.delivery_key, following.ingest_seq) == ("b", 3)
    assert await b.release_claim(following)
    again = await a.claim(1, ttl_seconds=5)
    assert again.delivery_key == "b" and again.token != following.token
    assert not await a.finish(following)
    assert await a.finish(again, failed=True)
    assert (await a.claim(1, ttl_seconds=5)).delivery_key == "d"
    assert [(row[0], row[1], row[2]) for row in await db.execute_fetchall(
        "SELECT status, diagnostic, payload FROM vk_inbox "
        "WHERE group_id=1 AND finished_at IS NOT NULL ORDER BY ingest_seq",
    )] == [("done", None, None), ("dead", "malformed_update", None),
           ("dead", "processing_failed", None)]


async def test_full_batch_is_all_or_nothing_and_duplicate_only_commit_can_advance(db, tmp_path):
    path = tmp_path / "test.db"
    inbox = SQLiteInbox(path, capacity=MAX_UPDATES)
    lease = await inbox.acquire(1, ttl_seconds=100)
    first = PollCommit(PollCursor(), "1", (delivery("existing"),))
    assert await inbox.commit(lease, first) is CommitResult.COMMITTED
    batch = tuple(delivery(i) for i in range(MAX_UPDATES))
    overflow = PollCommit(first.next_cursor(), "5", batch, GapReason.HISTORY_EXPIRED)
    assert (await inbox.poll_state(lease)).has_capacity  # a preflight only
    assert await inbox.commit(lease, overflow) is CommitResult.FULL
    assert (await inbox.poll_state(lease)).cursor == first.next_cursor()
    assert (await db.execute_fetchall("SELECT count(*) FROM vk_inbox"))[0][0] == 1
    assert await inbox.finish(await inbox.claim(1, ttl_seconds=50))
    assert await inbox.commit(lease, overflow) is CommitResult.COMMITTED
    assert not (await inbox.poll_state(lease)).has_capacity
    dedup = PollCommit(overflow.next_cursor(), "6", (delivery("existing"), batch[0]))
    restarted = SQLiteInbox(path, capacity=MAX_UPDATES)
    assert await restarted.commit(lease, dedup) is CommitResult.COMMITTED
    assert (await db.execute_fetchall("SELECT count(*) FROM vk_inbox"))[0][0] == MAX_UPDATES + 1


async def test_inbox_retention_bounds_keys_without_removing_pending(db, tmp_path):
    clock = Clock()
    inbox = SQLiteInbox(tmp_path / "test.db", clock=clock, capacity=MAX_UPDATES,
                        retained_capacity=MAX_UPDATES)
    lease = await inbox.acquire(1, ttl_seconds=MIN_RETENTION_SECONDS + 100)
    dead = tuple(Delivery(str(i), None, diagnostic="malformed_update")
                 for i in range(MAX_UPDATES - 1))
    start = PollCommit(PollCursor(), "1", (*dead, delivery("keep")))
    assert await inbox.commit(lease, start) is CommitResult.COMMITTED
    assert not (await inbox.poll_state(lease)).has_capacity
    extra = PollCommit(start.next_cursor(), "2", (delivery("extra"),))
    assert await inbox.commit(lease, extra) is CommitResult.FULL
    clock.now += MIN_RETENTION_SECONDS - 1
    assert await inbox.prune(1) == 0
    clock.now += 1
    assert await inbox.prune(2) == 0
    assert await inbox.prune(1, limit=1) == 1
    assert await inbox.commit(lease, extra) is CommitResult.COMMITTED
    assert await inbox.prune(1) == MAX_UPDATES - 2
    old = await inbox.claim(1, ttl_seconds=100)
    assert (old.delivery_key, old.ingest_seq) == ("keep", MAX_UPDATES)
    assert await inbox.finish(old)
    extra_claim = await inbox.claim(1, ttl_seconds=100)
    assert extra_claim.ingest_seq == MAX_UPDATES + 1


async def test_sql_failure_rolls_back_batch_and_cursor(db, tmp_path):
    path = tmp_path / "test.db"
    inbox = SQLiteInbox(path)
    lease = await inbox.acquire(1, ttl_seconds=30)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_cursor BEFORE UPDATE OF ts ON vk_poll_cursor
                        BEGIN SELECT RAISE(ABORT, 'fixture fault'); END""")
    change = PollCommit(PollCursor(), "1", (delivery("valid"),), GapReason.SERVER_RESET)
    with pytest.raises(sqlite3.IntegrityError, match="fixture fault"):
        await inbox.commit(lease, change)
    assert (await inbox.poll_state(lease)).cursor == PollCursor()
    assert await inbox.claim(1, ttl_seconds=30) is None
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DROP TRIGGER fail_cursor")
    foreign = replace(change, deliveries=(delivery("valid"), delivery("foreign", group=2)))
    with pytest.raises(ValueError, match="scope"):
        await inbox.commit(lease, foreign)
    assert await inbox.commit(lease, change) is CommitResult.COMMITTED
    assert (await inbox.claim(1, ttl_seconds=30)).ingest_seq == 1
