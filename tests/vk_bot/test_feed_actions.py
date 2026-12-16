from __future__ import annotations

import pytest

from app.db.database import connect
from app.vk.domain.feed_actions import ActionResult, FeedActionConsumer

from .test_runner import PEER, ingest, message, runtime


async def setup(conn, workers):
    chat = await workers.store.allocate_chat(PEER, "conversation")
    await conn.execute(
        "INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id, owner_platform) "
        "VALUES (9, 'org', 1, 18, 'vk')",
    )
    await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
    await conn.execute(
        "INSERT INTO message_feed_groups(chat_id, platform) VALUES (?, 'vk')", (chat.chat_id,),
    )
    await conn.execute(
        "INSERT INTO portal_members(org_id, platform, telegram_id, role_key, created_at) "
        "VALUES (9, 'vk', 18, 'owner', 1)",
    )
    await conn.execute(
        "INSERT INTO portal_sessions(token, telegram_id, active_org_id, created_at, expires_at, "
        "platform) VALUES ('fixture-digest', 18, 9, 1, 200, 'vk')",
    )
    await conn.commit()
    assert await workers.feed.capture(chat, await ingest(workers, message())) is not None
    await conn.execute(
        "INSERT INTO feed_actions(id, platform, bot_id, actor_platform, chat_id, message_id, "
        "org_id, actor_telegram_id, action, target_user_id, session_digest, created_at, "
        "updated_at) "
        "VALUES (1, 'vk', 7, 'vk', ?, 5, 9, 18, 'delete', 15, 'fixture-digest', 100, 100)",
        (chat.chat_id,),
    )
    await conn.execute(
        "INSERT INTO feed_actions(id, chat_id, message_id, org_id, actor_telegram_id, action, "
        "created_at, updated_at) VALUES (2, -100, 5, 9, 18, 'delete', 100, 100)",
    )
    await conn.commit()


async def state(conn):
    return [tuple(row) for row in await conn.execute_fetchall(
        "SELECT status, error_code, effect, attempts FROM feed_actions ORDER BY id",
    )]


@pytest.mark.parametrize("mode,expected", [
    ("confirmed", ("succeeded", None, "deleted", 1)),
    ("changed_after_call", ("unknown", "unconfirmed", None, 1)),
    ("logged_out", ("failed", "forbidden", None, 1)),
    ("wrong_platform", ("failed", "forbidden", None, 1)),
    ("unapproved", ("queued", None, None, 0)),
    ("wrong_bot", ("queued", None, None, 0)),
])
async def test_vk_feed_queue_checks_scope_and_never_touches_telegram(tmp_path, mode, expected):
    async with runtime(tmp_path) as (path, workers):
        conn = await connect(path)
        try:
            await setup(conn, workers)
            calls = []

            async def execute(action):
                calls.append(action)
                assert (action.actor_platform, action.actor_id, action.target_user_id) == (
                    "vk", 18, 15,
                )
                assert (action.peer_id, action.message_id) == (PEER, 5)
                if mode == "changed_after_call":
                    await conn.execute("UPDATE chats SET org_id=NULL")
                    await conn.commit()
                return ActionResult("succeeded", effect="deleted")

            if mode == "logged_out":
                await conn.execute("DELETE FROM portal_sessions")
            elif mode == "wrong_platform":
                await conn.execute("UPDATE feed_actions SET actor_platform='telegram' WHERE id=1")
            await conn.commit()
            consumer = FeedActionConsumer(
                path, bot_id=8 if mode == "wrong_bot" else 7, peers=frozenset({PEER}),
                executors=None if mode == "unapproved" else {"delete": execute},
                clock=workers.clock,
            )
            assert await consumer.run_once() is (expected[0] != "queued")
            assert not await consumer.run_once()
            assert len(calls) == (mode in {"confirmed", "changed_after_call"})
            assert await state(conn) == [expected, ("queued", None, None, 0)]
        finally:
            await conn.close()


async def test_lost_feed_claim_is_unknown_not_retried(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        conn = await connect(path)
        try:
            await setup(conn, workers)

            async def unexpected(_):
                pytest.fail("must not dispatch an expired claim")

            consumer = FeedActionConsumer(
                path, bot_id=7, peers=frozenset({PEER}),
                executors={"delete": unexpected}, clock=workers.clock,
            )
            stale = await consumer._claim()
            workers.clock.now += 46
            assert not await consumer.run_once()
            assert not await consumer._finish(stale, ActionResult("succeeded", effect="deleted"))
            assert (await state(conn))[0] == ("unknown", "unconfirmed", None, 1)
        finally:
            await conn.close()
