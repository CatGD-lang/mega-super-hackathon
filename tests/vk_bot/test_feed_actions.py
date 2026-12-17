from __future__ import annotations

import asyncio

import pytest

from app.db.database import connect
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import SQLiteOperations
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor, update_sanction_audit
from app.vk.domain.feed_actions import ActionResult, FeedActionConsumer
from app.vk.domain.feed_effects import FeedEffects
from app.vk.domain.feed_grants import FeedGrantObserver
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.router import Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.runner import RuntimePolicy
from app.vk.transport.errors import VkUnknownOutcome
from app.vk.transport.events import Delivery, MemberChange
from app.vk.transport.inbox import CommitResult, GapReason, PollCommit

from .test_moderation import Analyzer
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
    original = await ingest(workers, message())
    assert await workers.feed.capture(chat, original) is not None
    assert await workers.inbox.finish(original)
    await conn.execute(
        "INSERT OR IGNORE INTO seen_users(platform,chat_id,user_id,first_seen,last_seen) "
        "VALUES ('vk',?,15,100,100)", (chat.chat_id,),
    )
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


@pytest.mark.parametrize("kind", ["mute", "ban"])
@pytest.mark.parametrize("change", [None, "gap", "revoke"])
async def test_vk_panel_punishment_enforced_only_in_live_scope(tmp_path, kind, change):
    policy = RuntimePolicy(commands=True, self_service=True)
    async with runtime(tmp_path, policy=policy) as (path, workers):
        conn = await connect(path)
        try:
            await setup(conn, workers)
            chat = await workers.store.resolve_feed_chat(PEER)
            await conn.execute("UPDATE feed_actions SET action=? WHERE id=1", (kind,))
            await conn.commit()
            stop = asyncio.Event()
            calls = []

            async def call(method, params):
                if method == "messages.getConversationMembers":
                    return {"count": 2, "items": [
                        {"member_id": -7, "is_admin": True}, {"member_id": 15, "can_kick": True},
                    ]}
                if method == "messages.getConversationsById":
                    return {"count": 1, "items": [{
                        "peer": {"type": "chat", "id": PEER},
                        "chat_settings": {"state": "in", "owner_id": 18, "admin_ids": [-7, 18],
                                          "acl": {"can_moderate": True}},
                    }]}
                if method == "messages.getByConversationMessageId":
                    cmid, = params["conversation_message_ids"]
                    original = {"peer_id": PEER, "conversation_message_id": cmid, "from_id": 15}
                    if kind == "ban" and cmid == 7:
                        original.update(date=102, action={"type": "chat_invite_user", "member_id": 15})
                    return {"count": 1, "items": [original]}
                calls.append((method, params))
                if workers.clock.now == 102:
                    stop.set()
                if method == "messages.delete":
                    assert params == {"peer_id": PEER, "cmids": [7], "delete_for_all": 1}
                    return [{"conversation_message_id": 7, "response": 1}]
                assert method == "messages.removeChatUser" and params == {"chat_id": 12, "member_id": 15}
                return 1

            workers.client.call = call
            directory = Directory(workers.client, workers.store, clock=workers.clock)
            lease = await workers.inbox.acquire(7, ttl_seconds=100)
            cursor = (await workers.inbox.poll_state(lease)).cursor
            assert await workers.inbox.commit(lease, PollCommit(cursor, "2")) is CommitResult.COMMITTED
            observer = FeedGrantObserver(path, directory, lease, clock=workers.clock)
            await observer.refresh()
            effects = FeedEffects(workers.client, directory, bot_id=7, live_grants=observer)
            worker = FeedActionConsumer(path, bot_id=7, peers=None, prepare=effects.prepare,
                                        enabled=lambda: True, clock=workers.clock)
            assert await worker.run_once()
            assert (await state(conn))[0] == ("succeeded", None, "emulated", 1)
            assert [x[0] for x in calls] == (["messages.removeChatUser"] if kind == "ban" else [])
            calls.clear()

            workers.operations = SQLiteOperations(path, clock=workers.clock, on_terminal=update_sanction_audit)
            sanctions = workers.sanctions = SanctionExecutor(
                workers.client, workers.store, workers.operations, directory=directory,
                panel_grants=observer, clock=workers.clock,
            )
            assert not sanctions.supports_action(chat, deletes=True, automatic=True, org_id=9)
            assert not sanctions.supports_ban(chat, 9)
            records = ModerationRecords(path, clock=workers.clock)
            workers.handler = Router(
                workers.store, directory, Moderator(
                    workers.store, Analyzer(), directory=directory, records=records,
                    executor=sanctions, clock=workers.clock,
                ), None, ButtonRegistry(bot_id=7), records=records,
                manual_sanctions=ManualSanctions(path, directory, sanctions, clock=workers.clock),
            )
            workers.clock.now = 102
            event = message(cmid=7, occurred_at=102, text="synthetic follow-up") if kind == "mute" else MemberChange(
                bot_id=7, native_peer_id=PEER, native_author_id=18, cmid=7, member_id=15,
                action="chat_invite_user", occurred_at=102,
            )
            cursor = (await workers.inbox.poll_state(lease)).cursor
            assert await workers.inbox.commit(lease, PollCommit(
                cursor, "3", (Delivery("follow-up", PEER, event),),
            )) is CommitResult.COMMITTED
            claim = await workers.inbox.claim(7, ttl_seconds=30)
            assert claim is not None
            await workers.handle(claim)
            method = "messages.delete" if kind == "mute" else "messages.removeChatUser"
            query = "SELECT status FROM vk_operations WHERE method=?"
            assert [row[0] for row in await conn.execute_fetchall(query, (method,))] == ["queued"]

            if change == "gap":
                cursor = (await workers.inbox.poll_state(lease)).cursor
                assert await workers.inbox.commit(lease, PollCommit(
                    cursor, "4", gap=GapReason.HISTORY_EXPIRED,
                )) is CommitResult.COMMITTED
            elif change == "revoke":
                await conn.execute("UPDATE punishments SET revoked_at=102 WHERE kind=?", (kind,))
                await conn.commit()
            if change is None:
                await asyncio.wait_for(workers.dispatch_sanctions(stop), timeout=3)
                assert [x[0] for x in calls] == [method]
            else:
                claim = await workers.operations.claim(7, ttl_seconds=30, method=method)
                await sanctions.dispatch_claim(claim)
                assert not calls
            expected = "succeeded" if change is None else "failed"
            assert [row[0] for row in await conn.execute_fetchall(query, (method,))] == [expected]
        finally:
            await conn.close()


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
            recovered = FeedActionConsumer(
                path, bot_id=7, peers=frozenset({PEER}), clock=workers.clock,
            )
            assert not await recovered.run_once()
            assert not await consumer._finish(stale, ActionResult("succeeded", effect="deleted"))
            assert (await state(conn))[0] == ("unknown", "unconfirmed", None, 1)
        finally:
            await conn.close()


@pytest.mark.parametrize("action,fault,status,code,effect", [
    ("delete", None, "succeeded", None, "deleted"),
    ("delete", "bad-result", "unknown", "unconfirmed", None),
    ("delete", "bad-author", "failed", "no_rights", None),
    ("delete", "immunity-race", "failed", "forbidden", None),
    ("delete", "logout-race", "failed", "forbidden", None),
    ("delete", "disable-race", "failed", "forbidden", None),
    ("delete", "rebind-during", "unknown", "unconfirmed", None),
    ("delete", "other-org-grant", "failed", "unsupported", None),
    ("delete", "review-no-punish", "failed", "forbidden", None),
    ("kick", None, "succeeded", None, "native"),
    ("kick", "protected-target", "failed", "no_rights", None),
    ("mute", None, "succeeded", None, "emulated"),
    ("mute", "gap", "failed", "forbidden", None),
    ("ban", None, "succeeded", None, "emulated"),
    ("ban", "gap", "failed", "forbidden", None),
    ("ban", "timeout", "unknown", "unconfirmed", None),
    ("ban", "logout-during", "unknown", "unconfirmed", None),
    ("pin", None, "succeeded", None, "native"),
    ("pin", "bad-result", "unknown", "unconfirmed", None),
    ("unpin", None, "failed", "unsupported", None),
    ("unban", None, "succeeded", None, "emulated"),
    ("unmute", None, "succeeded", None, "emulated"),
    ("unmute", "expired", "failed", "forbidden", None),
])
async def test_vk_feed_effects_require_current_scope_and_provider_proof(
    tmp_path, action, fault, status, code, effect,
):
    async with runtime(tmp_path) as (path, workers):
        conn = await connect(path)
        try:
            await setup(conn, workers)
            rows = await conn.execute_fetchall("SELECT chat_id FROM feed_actions WHERE id=1")
            chat_id = rows[0][0]
            release = action in {"unban", "unmute"}
            if release:
                await conn.execute(
                    'INSERT INTO punishments (id,platform,org_id,chat_id,user_id,kind,source,'
                    'reason,created_at,"until",effect) '
                    "VALUES (1,'vk',9,?,15,?,'manual','manual',1,?,'emulated')",
                    (chat_id, action[2:], 100 if fault == "expired" else 200),
                )
            await conn.execute("UPDATE feed_actions SET action=?,punishment_id=? WHERE id=1",
                               (action, 1 if release else None))
            if fault == "gap":
                await conn.execute("UPDATE vk_poll_cursor SET gap_reason='history_expired'")
            if fault == "review-no-punish":
                await conn.execute(
                    "INSERT INTO events(platform,bot_id,chat_id,org_id,user_id,message_id,"
                    "verdict,score,findings_json,action,created_at) "
                    "VALUES ('vk',7,?,9,15,5,'review',0,'[]','review_no_punish',100)", (chat_id,),
                )
            await conn.commit()
            external = []

            async def call(method, params):
                original = {"peer_id": PEER, "conversation_message_id": 5,
                            "from_id": 16 if fault == "bad-author" else 15}
                if method == "messages.getByConversationMessageId":
                    assert params == {"peer_id": PEER, "conversation_message_ids": [5]}
                    return {"count": 1, "items": [original]}
                if method == "messages.getConversationMembers":
                    assert params["peer_id"] == PEER
                    if fault == "logout-race":
                        await conn.execute("DELETE FROM portal_sessions")
                    await conn.commit()
                    return {"count": 2, "items": [
                        {"member_id": -7, "is_admin": True},
                        {"member_id": 15, "is_admin": fault == "protected-target",
                         "is_owner": False, "can_kick": True},
                    ]}
                external.append(method)
                if fault == "rebind-during":
                    await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?", (chat_id,))
                if fault == "logout-during":
                    await conn.execute("DELETE FROM portal_sessions")
                await conn.commit()
                if fault == "timeout":
                    raise VkUnknownOutcome("fixture")
                if method == "messages.delete":
                    assert params == {"peer_id": PEER, "cmids": [5], "delete_for_all": 1}
                    return [{"conversation_message_id": 6 if fault == "bad-result" else 5,
                             "response": 1}]
                if method == "messages.pin":
                    assert params == {"peer_id": PEER, "cmid": 5}
                    return {**original, "peer_id": PEER + int(fault == "bad-result")}
                assert method == "messages.removeChatUser"
                assert params == {"chat_id": 12, "member_id": 15}
                return 1

            workers.client.call = call
            directory = Directory(workers.client, workers.store, clock=workers.clock)
            adapter = FeedEffects(
                workers.client, directory, bot_id=7, capabilities=lambda _: EffectCapabilities(
                    delete_for_all=True, kick=True, full_message_stream=True,
                    verified_join_stream=True, pin=True, feed_actions=frozenset({action}),
                    feed_org_id=10 if fault == "other-org-grant" else 9,
                ),
            )
            enabled = True

            async def prepare(task):
                nonlocal enabled
                plan = await adapter.prepare(task)
                if fault == "disable-race":
                    enabled = False
                if fault == "immunity-race":
                    await conn.execute(
                        'INSERT INTO immunities(platform,chat_id,user_id,"until",granted_by,'
                        "created_at) VALUES ('vk',?,15,200,18,100)", (chat_id,),
                    )
                    await conn.commit()
                return plan

            consumer = FeedActionConsumer(
                path, bot_id=7, peers=frozenset({PEER}), clock=workers.clock,
                prepare=prepare, enabled=lambda: enabled,
            )
            assert await consumer.run_once()
            assert not await consumer.run_once()
            assert await state(conn) == [(status, code, effect, 1), ("queued", None, None, 0)]
            if action in {"delete", "ban", "kick", "pin"} and status != "failed":
                assert len(external) == 1
            else:
                assert external == []
            rows = await conn.execute_fetchall(
                'SELECT kind, revoked_at, "until" FROM punishments ORDER BY id',
            )
            if release:
                assert [tuple(row) for row in rows] == [
                    (action[2:], 100 if status == "succeeded" else None,
                     100 if fault == "expired" else 200),
                ]
            elif action in {"mute", "ban"} and status == "succeeded":
                assert [tuple(row) for row in rows] == [
                    (action, None, 3700 if action == "mute" else None),
                ]
            else:
                assert not rows
        finally:
            await conn.close()
