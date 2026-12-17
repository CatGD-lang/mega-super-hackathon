import shutil

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.services.feed import purge_feed
from app.services.feed_policy import RETENTION_SECONDS
from web.db_api import dashboard_stats


async def test_global_budget_trims_oldest_originals_and_edits(db):
    await db.execute(
        """WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 19950)
           INSERT INTO message_feed(chat_id, message_id, org_id, created_at)
           SELECT -1001, n, 1, n * 2 FROM seq"""
    )
    await db.execute(
        """WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 51)
           INSERT INTO message_feed_edits(chat_id, message_id, org_id, created_at, revision_key)
           SELECT -1002, n, 2, n * 2 - 1, 'edit' FROM seq"""
    )
    await db.commit()
    async with db.execute("SELECT total, max_rows FROM message_feed_budget") as cur:
        assert tuple(await cur.fetchone()) == (19901, 20000)
    async with db.execute("SELECT count(*), min(created_at) FROM message_feed_entries") as cur:
        assert tuple(await cur.fetchone()) == (19901, 101)

    # Expiry also releases space in the same budget, even across multiple batches.
    assert await purge_feed(db, now=RETENTION_SECONDS + 1000) == 451
    async with db.execute("SELECT total FROM message_feed_budget") as cur:
        assert (await cur.fetchone())[0] == 19450


async def test_dashboard_returns_exact_utc_bucket_bounds(db):
    now = 100 * 86400 + 12345
    data = await dashboard_stats(db, now=now, days=14)
    buckets = data["daily"]
    assert buckets[0]["bucket_start"] == now - RETENTION_SECONDS
    assert buckets[-1]["bucket_end"] == now + 1  # include the snapshot's current second
    for a, b in zip(buckets[:-1], buckets[1:], strict=True):
        assert a["bucket_end"] == b["bucket_start"]


async def test_retention_upgrade_caps_existing_history(tmp_path):
    prior = tmp_path / "prior"
    prior.mkdir()
    for migration in MIGRATIONS_DIR.glob("*.sql"):
        if migration.name < "018_":
            shutil.copyfile(migration, prior / migration.name)
    db = await connect(tmp_path / "upgrade.db")
    try:
        await init_db(db, prior)
        await db.execute(
            """INSERT INTO feed_actions(id, chat_id, message_id, org_id, actor_telegram_id, action,
                                        status, claim_token, attempts, created_at, updated_at)
               VALUES (17, -1001, 1, 1, 1, 'pin', 'running', 'owned', 1, 10, 11)"""
        )
        await db.execute(
            """WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 20150)
               INSERT INTO message_feed(chat_id, message_id, org_id, created_at)
               SELECT -1001, n, 1, n FROM seq"""
        )
        await db.commit()
        assert await init_db(db) == [
            "018_message_feed_retention", "019_dashboard_feed_event_lookup",
            "020_feed_punishment_release",
            "021_quarantine_delete_confirmation",
            "022_feed_media_extension",
            "023_feed_content_label",
            "024_feed_video_note_media",
            "025_feed_via_bot",
            "026_portal_avatars",
            "027_vk_scope",
            "028_vk_ingress",
            "029_vk_report_scope",
            "030_portal_identity_links",
            "031_vk_feed_names",
            "032_vk_feed_grants",
            "033_phylax_branding",
        ]
        async with db.execute(
            "SELECT id, status, claim_token, attempts, punishment_id FROM feed_actions"
        ) as cur:
            assert tuple(await cur.fetchone()) == (17, "running", "owned", 1, None)
        async with db.execute("SELECT count(*), min(created_at) FROM message_feed") as cur:
            assert tuple(await cur.fetchone()) == (20000, 151)
    finally:
        await db.close()
