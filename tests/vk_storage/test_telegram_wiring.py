"""TG runtime regressions with VK rows already in the same SQLite file."""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot import build_app
from app.db.database import connect
from app.db.repositories import Repositories
from app.handlers.commands import cmd_stats
from app.services import portal
from app.services.feed_actions import FeedActionConsumer
from app.services.lockdown import SqliteLockdownStore
from app.services.rating import RatingService
from app.texts import ru
from app.utils.settings import Settings

TG_CHAT = -1001
VK_CHAT = -(2**52)
GROUP_ID = 42
MESSAGE_ID = 19
USER_ID = 7


async def test_tg_start_recovers_only_telegram_pending_deletes(db, tmp_path, monkeypatch):
    # Same native message number, different chat and provider. Both are overdue.
    await db.executemany(
        """INSERT INTO pending_deletes(platform, bot_id, chat_id, message_id, delete_at, created_at)
           VALUES (?, ?, ?, ?, 1, 0)""",
        [("telegram", None, TG_CHAT, MESSAGE_ID), ("vk", GROUP_ID, VK_CHAT, MESSAGE_ID)],
    )
    await db.commit()
    monkeypatch.setenv("SHIELD_STORE", "sqlite")
    bot = SimpleNamespace(delete_message=AsyncMock(), session=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr("app.bot.create_bot", lambda settings: bot)
    settings = Settings(
        bot_token="123456789:" + "A" * 35, database_path=tmp_path / "test.db", allowed_chat_ids=(),
    )
    app = await build_app(settings)
    try:
        assert app.executor is not None
        await asyncio.gather(*tuple(app.executor._tasks))
        bot.delete_message.assert_awaited_once_with(TG_CHAT, MESSAGE_ID)
        # Inspect from a separate connection to prove recovery committed only its own row.
        conn = await connect(settings.database_path)
        try:
            async with conn.execute(
                "SELECT platform, bot_id, chat_id, message_id FROM pending_deletes"
            ) as cur:
                rows = [tuple(row) for row in await cur.fetchall()]
            assert rows == [("vk", GROUP_ID, VK_CHAT, MESSAGE_ID)]
        finally:
            await conn.close()
    finally:
        await app.close()


async def test_unmodified_tg_stats_ignores_vk_events_and_warnings(db, monkeypatch):
    repos = Repositories.from_connection(db, platform="telegram")
    await repos.chats.get_or_create(TG_CHAT)
    await db.execute(
        """INSERT INTO chats(platform, bot_id, native_peer_id, peer_kind, chat_id,
                            created_at, updated_at)
           VALUES ('vk', ?, 2000000001, 'conversation', ?, 1, 1)""",
        (GROUP_ID, VK_CHAT),
    )
    await db.executemany(
        """INSERT INTO events(platform, bot_id, chat_id, message_id, user_id, verdict, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 1)""",
        [
            ("telegram", None, TG_CHAT, MESSAGE_ID, USER_ID, "allow"),
            ("vk", GROUP_ID, VK_CHAT, MESSAGE_ID, USER_ID, "block"),
        ],
    )
    await db.execute(
        "INSERT INTO warnings(platform, chat_id, user_id, created_at) VALUES ('vk', ?, ?, 1)",
        (VK_CHAT, USER_ID),
    )
    await db.commit()
    message = SimpleNamespace(
        chat=SimpleNamespace(id=TG_CHAT, title=None, type="supergroup"),
        from_user=SimpleNamespace(id=USER_ID),
        answer=AsyncMock(),
    )
    bot = SimpleNamespace(id=123, get_chat_member=AsyncMock(return_value=SimpleNamespace(
        status="administrator", can_delete_messages=True, can_restrict_members=True,
    )))
    # Check the numbers without coupling the scope test to display labels.
    monkeypatch.setattr(ru, "STATS", "{total} {allow} {review} {block} {warnings}")
    await cmd_stats(message, bot, db, repos)
    message.answer.assert_awaited_once_with("1 1 0 0 0")


@pytest.mark.parametrize("table, extra", [("events", ", verdict"), ("warnings", "")])
@pytest.mark.parametrize("platform, wrong_chat", [("vk", TG_CHAT), ("telegram", VK_CHAT)])
async def test_stats_tables_enforce_platform_chat_range(db, table, extra, platform, wrong_chat):
    values = ", 'block'" if extra else ""
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            f"INSERT INTO {table}(platform, chat_id, user_id, created_at{extra}) "
            f"VALUES (?, ?, ?, 1{values})",
            (platform, wrong_chat, USER_ID),
        )


async def test_telegram_rating_and_lockdown_background_ignore_vk(db):
    await db.executemany(
        """INSERT INTO punishments(platform, chat_id, user_id, kind, source, created_at)
           VALUES (?, ?, ?, ?, 'manual', 1)""",
        [("telegram", TG_CHAT, USER_ID, "warn"), ("vk", VK_CHAT, USER_ID, "ban")],
    )
    await db.executemany(
        """INSERT INTO lockdowns(platform, chat_id, kind, until, created_at)
           VALUES (?, ?, 'raid', 2, 1)""",
        [("telegram", TG_CHAT), ("vk", VK_CHAT)],
    )
    await db.commit()
    rating = await RatingService(db).get(TG_CHAT, USER_ID)
    assert rating.local == rating.overall == 3
    assert [row.chat_id for row in await SqliteLockdownStore(db).due(3)] == [TG_CHAT]


async def test_telegram_portal_does_not_resolve_vk_owner_or_profile(db):
    await db.execute(
        """INSERT INTO portal_orgs(id, owner_platform, owner_telegram_id, name, created_at)
           VALUES (1, 'vk', ?, 'VK org', 1)""",
        (USER_ID,),
    )
    await db.execute(
        """INSERT INTO portal_members(org_id, platform, telegram_id, role_key, created_at)
           VALUES (1, 'vk', ?, 'owner', 1)""",
        (USER_ID,),
    )
    await db.execute(
        """INSERT INTO portal_profiles(platform, telegram_id, first_name, updated_at)
           VALUES ('vk', ?, 'VK name', 1)""",
        (USER_ID,),
    )
    assert await portal.list_orgs(db, USER_ID) == []
    assert await portal.get_membership(db, 1, USER_ID) is None
    assert await portal.get_profile(db, USER_ID) is None
    with pytest.raises(portal.PortalError) as denied:
        await portal.create_connect_code(db, 1, USER_ID)
    assert denied.value.code == "forbidden"
    await portal.touch_profile(db, USER_ID, first_name="TG name")
    assert (await portal.get_profile(db, USER_ID))["display_name"] == "TG name"
    async with db.execute("SELECT first_name FROM portal_profiles WHERE platform = 'vk'") as cur:
        assert (await cur.fetchone())[0] == "VK name"


async def test_telegram_feed_worker_never_claims_vk_jobs(db, tmp_path):
    await db.executemany(
        """INSERT INTO feed_actions(platform, bot_id, chat_id, message_id, org_id,
                                    actor_telegram_id, action, created_at, updated_at)
           VALUES (?, ?, ?, ?, 1, ?, 'pin', ?, 1)""",
        [
            ("vk", GROUP_ID, VK_CHAT, MESSAGE_ID, USER_ID, 1),
            ("telegram", None, TG_CHAT, MESSAGE_ID, USER_ID, 2),
        ],
    )
    await db.commit()
    worker = FeedActionConsumer(SimpleNamespace(), db_path=tmp_path / "test.db")
    try:
        claimed = await worker.claim()
        assert claimed is not None and claimed.chat_id == TG_CHAT
        assert await worker.claim() is None
    finally:
        await worker.close()
