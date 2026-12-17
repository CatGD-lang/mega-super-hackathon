from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from app.db.vk_storage.operations import SQLiteOperations
from app.db.vk_storage.scoped import ScopedStore
from app.utils.settings import DEFAULT_NOTICE_TTL
from app.vk import runner
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import UNAVAILABLE
from app.vk.domain.local_modes import LocalModes
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.pending_deletes import PendingDeletes
from app.vk.domain.portal import PortalStore
from app.vk.domain.router import Router
from app.vk.transport.errors import VkError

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
        assert "выключен" in reply["message"]
        assert ("Подтверждённых исключений: 7." in reply["message"]) == (kind == "raid")


@pytest.mark.parametrize("name", ["ro", "kickall"])
async def test_start_commands_are_closed_even_for_admin(tmp_path, name):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        workers.client.answer = {"count": 1, "items": [{"member_id": 15, "is_admin": True}]}
        claim = await ingest(workers, message(text=f"/{name} 1h"))
        await modes(path, workers).apply(claim, chat, name, 3600, expected_org=None)
        assert sql(path, "SELECT * FROM lockdowns") == []
        assert pending(path)[0][2]["message"] == UNAVAILABLE
        assert [method for method, _ in workers.client.calls] == ["messages.getConversationMembers"]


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
            assert "права" in pending(path)[0][2]["message"]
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
        assert "истёк" in notice["message"] and "исключений: 2" in notice["message"]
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
        assert ("выключен" if manual_first else "не найден") in replies[0]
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
                can_delete=lambda ref: ref == chat and outcome != "closed", clock=workers.clock,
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
