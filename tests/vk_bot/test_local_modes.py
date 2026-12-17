from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import SQLiteOperations
from app.db.vk_storage.scoped import ScopedStore
from app.utils.settings import DEFAULT_NOTICE_TTL
from app.vk import runner
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import EFFECT_DISABLED, STREAM_UNAVAILABLE
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor
from app.vk.domain.local_modes import LocalModes
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.pending_deletes import PendingDeletes
from app.vk.domain.portal import PortalStore
from app.vk.domain.router import Router
from app.vk.transport.errors import VkError, VkUnknownOutcome
from app.vk.transport.events import MemberChange

from .test_moderation import HELP, Analyzer
from .test_runner import PEER, ingest, message, runtime


def modes(path, workers):
    return LocalModes(path, Directory(workers.client, workers.store), bot_id=7,
                      peers=frozenset({PEER}), clock=workers.clock)


async def foreign_chat(path):
    other = await ScopedStore.open(path, bot_id=8)
    try:
        return await other.allocate_chat(PEER, "conversation")
    finally:
        await other.close()


def sql(path, statement, params=()):
    conn = sqlite3.connect(path)
    try:
        with conn:
            return conn.execute(statement, params).fetchall()
    finally:
        conn.close()


def seed(path, chat_id, kind, until=None, *, kicked=0, platform="vk"):
    sql(path, '''INSERT INTO lockdowns(platform, chat_id, kind, "until", created_at, kicked)
                 VALUES (?, ?, ?, ?, 50, ?)''', (platform, chat_id, kind, until, kicked))


def pending(path):
    return [(group, peer, json.loads(body)) for group, peer, body in sql(
        path, "SELECT group_id, peer_id, params_json FROM vk_operations WHERE status = 'queued'",
    )]


@pytest.mark.parametrize(("name", "kind", "admin"), [
    ("rooff", "ro", False), ("kickalloff", "raid", True),
])
async def test_off_removes_only_own_mode_and_replies_once(tmp_path, name, kind, admin):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        foreign = await foreign_chat(path)
        seed(path, foreign.chat_id, kind)
        seed(path, -999, kind, platform="telegram")
        seed(path, chat.chat_id, "ro")
        seed(path, chat.chat_id, "raid", kicked=7)
        sql(path, "INSERT INTO staff(platform, chat_id, user_id, role, created_at) "
                  "VALUES ('vk', ?, 15, 'moderator', 50)", (chat.chat_id,))

        async def call(method, params):
            assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
            return {"count": 1, "items": [{"member_id": 15, "is_admin": admin}]}

        workers.client.call = call
        service = modes(path, workers)
        claim = await ingest(workers, message(text=f"/{name}"))
        for _ in range(2):
            assert await service.apply(claim, chat, name, None, expected_org=None) == ()
        assert set(sql(path, "SELECT chat_id, kind FROM lockdowns")) == {
            (chat.chat_id, "raid" if kind == "ro" else "ro"),
            (foreign.chat_id, kind), (-999, kind),
        }
        assert sql(path, "SELECT count(*) FROM events") == [(0,)]
        assert sql(path, "SELECT count(*) FROM punishments") == [(0,)]
        assert sql(path, "SELECT status FROM vk_inbox") == [("done",)]
        (bot, peer, reply), = pending(path)
        assert (bot, peer) == (7, PEER)
        assert json.loads(reply["forward"]) == {
            "is_reply": 1, "peer_id": PEER, "conversation_message_ids": [5],
        }
        assert ("Чат снова открыт" if kind == "ro" else "Всего исключено: 7") in reply["message"]


@pytest.mark.parametrize("name", ["ro", "kickall"])
async def test_start_commands_are_closed_even_for_admin(tmp_path, name):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        workers.client.answer = {"count": 1, "items": [{"member_id": 15, "is_admin": True}]}
        claim = await ingest(workers, message(text=f"/{name} 1h"))
        await modes(path, workers).apply(claim, chat, name, 3600, expected_org=None)
        assert sql(path, "SELECT * FROM lockdowns") == []
        assert pending(path)[0][2]["message"] == EFFECT_DISABLED
        assert [method for method, _ in workers.client.calls] == ["messages.getConversationMembers"]


@pytest.mark.parametrize("fault", [
    "ok", "deadline", "off", "new-mode", "rebind", "gap", "admin", "whitelist", "help", "old",
])
async def test_ro_fences_eligible_messages_to_the_same_window(tmp_path, monkeypatch, fault):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr("app.vk.domain.commands.monotonic", workers.clock)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        sql(path, "INSERT INTO portal_orgs VALUES (9, 17, 'old', 100, 'vk'), "
                  "(10, 17, 'new', 100, 'vk')")
        sql(path, "UPDATE chats SET org_id=9, mode='off' WHERE chat_id=?", (chat.chat_id,))
        sql(path, "INSERT INTO message_feed_groups(chat_id, platform) VALUES (?, 'vk')",
            (chat.chat_id,))
        stop = asyncio.Event()
        removed = []

        async def call(method, params):
            assert params["peer_id"] == PEER
            if method == "messages.getConversationMembers":
                return {"count": 3, "items": [
                    {"member_id": -7, "is_admin": True}, {"member_id": 15, "is_admin": True},
                    {"member_id": 16, "is_admin": fault == "admin", "is_owner": False},
                ]}
            if method == "messages.getByConversationMessageId":
                return {"count": 1, "items": [
                    {"peer_id": PEER, "conversation_message_id": 6, "from_id": 16},
                ]}
            assert method == "messages.delete"
            assert params == {"peer_id": PEER, "cmids": [6], "delete_for_all": 1}
            removed.extend(params["cmids"])
            return [{"conversation_message_id": 6, "response": 1}]

        workers.client.call = call
        directory = Directory(workers.client, workers.store, clock=workers.clock)

        def executor():
            workers.operations = SQLiteOperations(
                path, clock=workers.clock, on_terminal=runner._update_operation_audit,
            )
            return SanctionExecutor(
                workers.client, workers.store, workers.operations, directory=directory,
                capabilities=lambda ref: EffectCapabilities(
                    delete_for_all=ref == chat, full_message_stream=ref == chat,
                ), clock=workers.clock,
            )

        workers.sanctions = executor()
        local = LocalModes(path, directory, bot_id=7, peers=frozenset({PEER}),
                           executor=workers.sanctions, clock=workers.clock)
        records = ModerationRecords(path, clock=workers.clock)
        analyzer = Analyzer(HELP) if fault == "help" else Analyzer()
        moderator = Moderator(workers.store, analyzer, directory=directory, records=records,
                              executor=workers.sanctions, local_modes=local, clock=workers.clock)
        buttons = ButtonRegistry(bot_id=7)
        workers.handler = Router(workers.store, directory, moderator, None, buttons,
                                 records=records, local_modes=local)
        duration = 60 if fault == "deadline" else None
        start = await ingest(workers, message(text="/ro 1m" if duration else "/ro"), "ro-on")
        await workers.handle(start)
        assert sql(path, 'SELECT "until" FROM lockdowns') == [(160 if duration else None,)]
        workers.clock.now = 101
        claim = await ingest(workers, message(
            cmid=6, native_author_id=16, occurred_at=100 if fault == "old" else 101,
        ), "new-message")
        await workers.handle(claim)
        assert sql(path, "SELECT message_id FROM message_feed WHERE platform='vk' AND message_id=6")
        operation = "SELECT status, attempts FROM vk_operations WHERE method='messages.delete'"
        if fault in {"admin", "help", "old"}:
            assert not sql(path, operation)
            return
        assert sql(path, operation) == [("queued", 0)]
        if fault in {"off", "new-mode"}:
            workers.clock.now = 103
            cmd = await ingest(workers, message(cmid=7, occurred_at=103, text="/rooff"), "ro-off")
            await workers.handle(cmd)
            assert not sql(path, "SELECT 1 FROM lockdowns")
            if fault == "new-mode":
                workers.clock.now = 106
                again = message(cmid=8, occurred_at=106, text="/ro")
                cmd = await ingest(workers, again, "ro-again")
                await workers.handle(cmd)
                assert sql(path, "SELECT created_at FROM lockdowns") == [(106,)]
        elif fault == "deadline":
            workers.clock.now = 160
        elif fault == "rebind":
            sql(path, "UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
        elif fault == "gap":
            sql(path, "UPDATE vk_poll_cursor SET gap_reason='history_expired'")
        elif fault == "whitelist":
            sql(path, "INSERT INTO whitelist(platform, chat_id, user_id, created_at) "
                      "VALUES ('vk', ?, 16, 101)", (chat.chat_id,))
        workers.sanctions = executor()

        async def end_on_idle(_stop, _delay):
            stop.set()

        monkeypatch.setattr(runner, "_pause", end_on_idle)
        await asyncio.wait_for(workers.dispatch_sanctions(stop), timeout=2)
        assert removed == ([6] if fault == "ok" else [])
        assert sql(path, operation) == ([("succeeded", 1)] if fault == "ok" else [("failed", 0)])


@pytest.mark.parametrize("fault", [
    "ok", "direct", "old", "wrong-action", "protected", "whitelist", "old-ban", "rights",
    "off", "deadline", "gap", "rebind", "unknown", "grant",
])
async def test_raid_counts_only_confirmed_kicks_inside_the_window(tmp_path, monkeypatch, fault):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr("app.vk.domain.commands.monotonic", workers.clock)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        sql(path, "INSERT INTO portal_orgs VALUES (9,17,'old',100,'vk'), (10,17,'new',100,'vk')")
        sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
        requests = []
        bot_admin = True

        async def call(method, params):
            if method == "messages.getConversationMembers":
                assert params["peer_id"] == PEER
                return {"count": 3, "items": [
                    {"member_id": -7, "is_admin": bot_admin}, {"member_id": 15, "is_admin": True},
                    {"member_id": 16, "is_admin": fault == "protected", "is_owner": False,
                     "can_kick": True},
                ]}
            if method == "messages.getByConversationMessageId":
                assert params == {"peer_id": PEER, "conversation_message_ids": [12]}
                return {"count": 1, "items": [{
                    "peer_id": PEER, "conversation_message_id": 12, "date": event.occurred_at,
                    "action": {"type": ("chat_invite_user" if fault == "wrong-action"
                                        else event.action), "member_id": 16},
                }]}
            assert (method, params) == ("messages.removeChatUser", {"chat_id": PEER - 2*10**9,
                                                                    "member_id": 16})
            requests.append(method)
            if fault == "unknown":
                raise VkUnknownOutcome("fixture")
            return 1

        workers.client.call = call
        workers.operations = SQLiteOperations(
            path, clock=workers.clock, on_terminal=runner._update_operation_audit,
        )
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.sanctions = SanctionExecutor(
            workers.client, workers.store, workers.operations, directory=directory,
            capabilities=lambda _: EffectCapabilities(
                full_message_stream=True, verified_join_stream=True, kick=True,
                raid_kick=fault != "grant",
            ), clock=workers.clock,
        )
        local = LocalModes(path, directory, bot_id=7, peers=frozenset({PEER}),
                           executor=workers.sanctions, clock=workers.clock)
        records = ModerationRecords(path, clock=workers.clock)
        workers.handler = Router(workers.store, directory, None, None, ButtonRegistry(bot_id=7),
                                 records=records, local_modes=local)
        text = "/kickall 1m" if fault == "deadline" else "/kickall"
        cmd = await ingest(workers, message(text=text))
        await workers.handle(cmd)
        if fault == "grant":
            assert not sql(path, "SELECT 1 FROM lockdowns")
            assert pending(path)[0][2]["message"] in {EFFECT_DISABLED, STREAM_UNAVAILABLE}
            return
        until = 160 if fault == "deadline" else 3700
        assert sql(path, 'SELECT "until" FROM lockdowns') == [(until,)]
        workers.clock.now = 103
        event = MemberChange(
            bot_id=7, native_peer_id=PEER, native_author_id=15, cmid=12, member_id=16,
            action="chat_invite_user" if fault == "direct" else "chat_invite_user_by_link",
            occurred_at=99 if fault == "old" else 103,
        )
        if fault == "whitelist":
            sql(path, "INSERT INTO whitelist(platform,chat_id,user_id,created_at) "
                      "VALUES ('vk',?,16,103)", (chat.chat_id,))
        if fault == "old-ban":
            sql(path, "INSERT INTO punishments(platform,chat_id,user_id,org_id,kind,source,reason,"
                      "created_at,effect) VALUES ('vk',?,16,9,'ban','manual','fixture',99,"
                      "'emulated')", (chat.chat_id,))
        claim = await ingest(workers, event, "raid-join")
        await workers.handle(claim)
        await workers.handle(claim)
        query = "SELECT status,attempts FROM vk_operations WHERE method='messages.removeChatUser'"
        if fault in {"direct", "old", "wrong-action", "protected", "whitelist", "old-ban"}:
            assert not sql(path, query)
            assert not requests
            return
        assert sql(path, query) == [("queued", 0)]
        if fault == "off":
            workers.clock.now = 106
            cmd = await ingest(workers, message(cmid=8, occurred_at=106, text="/kickalloff"), "end")
            await workers.handle(cmd)
            assert not sql(path, "SELECT 1 FROM lockdowns")
        elif fault == "deadline":
            workers.clock.now = 160
        elif fault == "rights":
            bot_admin = False
        elif fault == "gap":
            sql(path, "UPDATE vk_poll_cursor SET gap_reason='history_expired'")
        elif fault == "rebind":
            sql(path, "UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
        stop = asyncio.Event()

        async def end_on_idle(_stop, _delay):
            stop.set()

        monkeypatch.setattr(runner, "_pause", end_on_idle)
        await asyncio.wait_for(workers.dispatch_sanctions(stop), timeout=2)
        status = {"ok": "succeeded", "unknown": "unknown"}.get(fault, "failed")
        assert sql(path, query) == [(status, int(fault in {"ok", "unknown"}))]
        assert len(requests) == int(fault in {"ok", "unknown"})
        assert sql(path, "SELECT kicked FROM lockdowns") == (
            [] if fault == "off" else [(int(fault == "ok"),)]
        )


@pytest.mark.parametrize("fault", ["rights", "fence", "org", "insert", "peer"])
async def test_off_fails_closed(tmp_path, monkeypatch, fault):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        seed(path, chat.chat_id, "raid")
        if fault == "insert":
            sql(path, "CREATE TRIGGER reject_notice BEFORE INSERT ON vk_operations "
                      "BEGIN SELECT RAISE(ABORT, 'queue offline'); END")

        async def call(method, params):
            assert method == "messages.getConversationMembers" and params["peer_id"] == PEER
            if fault == "fence":
                workers.clock.now += 46
            if fault == "org":
                sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            return {"count": 1, "items": [{"member_id": 15, "is_admin": fault != "rights"}]}

        monkeypatch.setattr(workers.client, "call", call)
        other_peer = PEER + 1 if fault == "peer" else PEER
        claim = await ingest(workers, message(text="/kickalloff", native_peer_id=other_peer))
        service = modes(path, workers)
        if fault == "insert":
            with pytest.raises(sqlite3.IntegrityError, match="queue offline"):
                await service.apply(claim, chat, "kickalloff", None, expected_org=None)
        else:
            await service.apply(claim, chat, "kickalloff", None, expected_org=None)
        assert sql(path, "SELECT kind FROM lockdowns") == [("raid",)]
        if fault == "rights":
            assert "нет прав" in pending(path)[0][2]["message"]
        else:
            assert pending(path) == []
            assert sql(path, "SELECT status FROM vk_inbox") == [("claimed",)]


async def test_startup_is_silent_bounded_and_only_expires_own_conversations(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        own = await workers.store.allocate_chat(PEER, "conversation")
        unlisted = await workers.store.allocate_chat(PEER + 1, "conversation")
        future = await workers.store.allocate_chat(PEER + 2, "conversation")
        dm = await workers.store.allocate_chat(15, "dm")
        foreign = await foreign_chat(path)
        for chat in (own, unlisted, dm, foreign):
            seed(path, chat.chat_id, "ro", 100)
        seed(path, own.chat_id, "raid")
        seed(path, future.chat_id, "ro", 101)
        seed(path, -999, "ro", 90, platform="telegram")
        service = modes(path, workers)
        assert [await service.expire_due(limit=1) for _ in range(3)] == [1, 1, 0]
        assert set(sql(path, 'SELECT chat_id, kind, "until" FROM lockdowns')) == {
            (own.chat_id, "raid", None), (future.chat_id, "ro", 101),
            (dm.chat_id, "ro", 100), (foreign.chat_id, "ro", 100), (-999, "ro", 90),
        }
        assert workers.client.calls == [] and pending(path) == []
        for limit in (0, 65, True):
            with pytest.raises(ValueError):
                await service.expire_due(limit=limit)


@pytest.mark.parametrize("permission", ["ok", "lost", "unknown", "error"])
async def test_periodic_notice_scoped_one_shot_and_reauthorized(tmp_path, permission):
    async with runtime(tmp_path) as (path, workers):
        own = await workers.store.allocate_chat(PEER, "conversation")
        unlisted = await workers.store.allocate_chat(PEER + 1, "conversation")
        seed(path, own.chat_id, "raid", 100, kicked=2)
        seed(path, unlisted.chat_id, "ro", 100)
        foreign = await foreign_chat(path)
        seed(path, foreign.chat_id, "raid", 100, kicked=9)

        async def call(method, params):
            assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
            if permission == "error":
                raise VkError("unavailable")
            member = {"member_id": -7 if permission != "unknown" else -8,
                      "is_admin": permission == "ok"}
            return {"count": 1, "items": [member]}

        workers.client.call = call
        service = modes(path, workers)
        assert sum(await asyncio.gather(*(service.expire_due(notify=True) for _ in range(3)))) == 2
        assert await modes(path, workers).expire_due(notify=True) == 0  # restart
        assert sql(path, "SELECT chat_id FROM lockdowns") == [(foreign.chat_id,)]
        if permission != "ok":
            assert pending(path) == []
            return
        (bot, peer, notice), = pending(path)
        assert (bot, peer, notice["peer_ids"]) == (7, PEER, [PEER])
        assert "истёк" in notice["message"] and "Всего исключено: 2" in notice["message"]
        claim = await workers.operations.claim(7, ttl_seconds=30, method="messages.send")
        assert service.is_expiry_notice(claim.operation) and claim.operation.max_attempts == 1
        assert await service.authorize_notice(claim.operation)
        permission = "lost"
        assert not await service.authorize_notice(claim.operation)
        permission = "ok"
        sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (own.chat_id,))
        assert not await service.authorize_notice(claim.operation)


async def test_expiry_and_notice_rollback_together_and_ignore_renewal(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        seed(path, chat.chat_id, "ro", 100)
        service = modes(path, workers)

        async def renew(method, params):
            assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
            sql(path, 'UPDATE lockdowns SET "until"=200 WHERE chat_id=?', (chat.chat_id,))
            return {"count": 1, "items": [{"member_id": -7, "is_admin": True}]}

        workers.client.call = renew
        assert await service.expire_due(notify=True) == 0
        assert pending(path) == []
        workers.clock.now = 200
        sql(path, "CREATE TRIGGER reject_notice BEFORE INSERT ON vk_operations "
                  "BEGIN SELECT RAISE(ABORT, 'queue offline'); END")
        with pytest.raises(sqlite3.IntegrityError, match="queue offline"):
            await service.expire_due(notify=True)
        assert sql(path, "SELECT kind FROM lockdowns") == [("ro",)]
        assert pending(path) == []
        sql(path, "DROP TRIGGER reject_notice")
        assert await service.expire_due(notify=True) == 1
        assert len(pending(path)) == 1


@pytest.mark.parametrize("manual_first", [True, False])
async def test_manual_off_and_expiry_cannot_both_end_same_mode(tmp_path, manual_first):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        seed(path, chat.chat_id, "ro", 100)
        service = modes(path, workers)
        workers.client.answer = {"count": 2, "items": [
            {"member_id": 15, "is_admin": True}, {"member_id": -7, "is_admin": True},
        ]}
        claim = await ingest(workers, message(text="/rooff"))

        async def disable():
            await service.apply(claim, chat, "rooff", None, expected_org=None)

        if manual_first:
            await disable()
        assert await service.expire_due(notify=True) == int(not manual_first)
        if not manual_first:
            await disable()
        assert sql(path, "SELECT * FROM lockdowns") == []
        replies = [body["message"] for _, _, body in pending(path) if "forward" in body]
        assert len(replies) == 1
        assert ("Чат снова открыт" if manual_first else "не включён") in replies[0]
        assert sum("истёк" in body["message"] for _, _, body in pending(path)) == int(
            not manual_first,
        )


async def test_runtime_routes_off_and_expires_before_send(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        seed(path, chat.chat_id, "ro")
        seed(path, chat.chat_id, "raid", 101, kicked=2)
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.local_modes = modes(path, workers)
        workers.handler = Router(
            workers.store, directory, Moderator(workers.store, directory=directory),
            PortalStore(path, bot_id=7), ButtonRegistry(bot_id=7), local_modes=workers.local_modes,
        )
        base_call = workers.client.call
        admin = True

        async def call(method, params):
            if method == "messages.getConversationMembers":
                return {"count": 2, "items": [
                    {"member_id": 15, "is_admin": True}, {"member_id": -7, "is_admin": admin},
                ]}
            return await base_call(method, params)

        workers.client.call = call
        await workers.handle(await ingest(workers, message(text="/rooff")))
        assert sql(path, "SELECT kind FROM lockdowns") == [("raid",)]
        stop = asyncio.Event()

        async def advance(_stop, _delay):
            if workers.clock.now == 100:
                workers.clock.now = 101
            else:
                stop.set()

        monkeypatch.setattr(runner, "_pause", advance)
        await workers.maintain(stop)
        assert sql(path, "SELECT kind FROM lockdowns") == []
        assert len(pending(path)) == 2
        stop.clear()
        admin = False
        await workers.send(stop)
        statuses = sql(path, "SELECT status FROM vk_operations ORDER BY rowid")
        assert statuses == [("succeeded",), ("failed",)]
        assert len(workers.client.calls) == 1


@pytest.mark.parametrize("outcome", ["ok", "closed", "send_rebind", "partial"])
async def test_worker_recovers_only_confirmed_temporary_expiry_notice(tmp_path, outcome):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        sql(path, "INSERT INTO portal_orgs VALUES (9, 17, 'old', 100, 'vk'), "
                  "(10, 17, 'new', 100, 'vk')")
        sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
        seed(path, chat.chat_id, "ro", 100)
        workers.local_modes = modes(path, workers)
        stop = asyncio.Event()
        calls = []

        async def call(method, params):
            calls.append(method)
            if method == "messages.getConversationMembers":
                return {"count": 1, "items": [{"member_id": -7, "is_admin": True}]}
            if method == "messages.send":
                assert params["peer_ids"] == [PEER] and "peer_id" not in params
                if outcome == "send_rebind":
                    sql(path, "UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
                stop.set()
                return [{"peer_id": PEER, "conversation_message_id": 55, "message_id": 0}]
            if method == "messages.getByConversationMessageId":
                assert params == {"peer_id": PEER, "conversation_message_ids": [55]}
                return {"count": 1, "items": [
                    {"peer_id": PEER, "conversation_message_id": 55, "from_id": -7},
                ]}
            assert method == "messages.delete"
            assert params == {"peer_id": PEER, "cmids": [55], "delete_for_all": 1}
            stop.set()
            cmid = 56 if outcome == "partial" else 55
            return [{"conversation_message_id": cmid, "response": 1}]

        workers.client.call = call

        def reopen():
            workers.operations = SQLiteOperations(
                path, clock=workers.clock, on_terminal=runner._update_operation_audit,
            )
            workers.pending_deletes = PendingDeletes(
                workers.operations, workers.client, bot_id=7, peers=frozenset({PEER}),
                 can_delete=lambda ref, _: ref == chat and outcome != "closed", clock=workers.clock,
            )

        reopen()
        assert await workers.local_modes.expire_due(notify=True) == 1
        await asyncio.wait_for(workers.send(stop), timeout=2)
        due = 100 + DEFAULT_NOTICE_TTL
        pending_deletes = sql(path, "SELECT platform, bot_id, message_id, delete_at "
                                    "FROM pending_deletes")
        if outcome in {"closed", "send_rebind"}:
            assert pending_deletes == []
            assert "messages.delete" not in calls
            return
        assert pending_deletes == [("vk", 7, 55, due)]
        reopen()
        workers.clock.now = due
        stop.clear()
        await asyncio.wait_for(workers.dispatch_sanctions(stop), timeout=2)
        assert calls[-3:] == ["messages.getByConversationMessageId",
                             "messages.getConversationMembers", "messages.delete"]
        result = "unknown" if outcome == "partial" else "succeeded"
        statement = "SELECT status, attempts FROM vk_operations WHERE method = 'messages.delete'"
        assert sql(path, statement) == [(result, 1)]
        assert sql(path, "SELECT id FROM pending_deletes") == []
