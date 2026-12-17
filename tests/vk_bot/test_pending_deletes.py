from __future__ import annotations

import asyncio
import sqlite3

import pytest

from app.db.database import connect, init_db
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.db.vk_storage.scoped import ScopedStore
from app.vk.domain.pending_deletes import (
    DELETE_GRACE_SECONDS,
    PendingDeletes,
    update_pending_delete,
)
from app.vk.transport.errors import VkBatchError, VkItemResult, VkUnknownOutcome
from app.vk.transport.events import CHAT_BASE

PEER = CHAT_BASE + 12
BOT = 7
CMID = 5
GLOBAL_ID = 987
_SEND = "messages.send"
_DELETE = "messages.delete"
_LOOKUP = "messages.getByConversationMessageId"
_ROLES = "messages.getConversationMembers"


def sent(**fields):
    return [dict({"peer_id": PEER, "conversation_message_id": CMID, "message_id": GLOBAL_ID},
                 **fields)]


def answer(**fields):
    return [dict({"peer_id": PEER, "conversation_message_id": CMID, "response": 1}, **fields)]


class Fixture:
    now = 100.25
    allowed = True
    on_read = None
    on_delete = None

    def __init__(self, path):
        self.path = path
        self.calls = []
        self.payload = {"count": 1, "items": [dict(
            peer_id=PEER, conversation_message_id=CMID, from_id=-BOT, id=GLOBAL_ID,
        )]}
        self.members = {"items": [{"member_id": -BOT, "is_admin": 1}]}
        self.result = answer()
        self.ops = self.make_ops()

    def clock(self):
        return self.now

    def can_delete(self, chat, _org):
        return self.allowed and chat.native_peer_id == PEER

    def make_ops(self):
        return SQLiteOperations(self.path, clock=self.clock, on_terminal=update_pending_delete)

    def worker(self, *, operations=None, bot_id=BOT, peers=frozenset({PEER})):
        return PendingDeletes(operations or self.ops, self, bot_id=bot_id, peers=peers,
                              can_delete=self.can_delete, clock=self.clock)

    async def call(self, method, params):
        self.calls.append((method, params))
        if method == _LOOKUP:
            if self.on_read is not None:
                await self.on_read()
            return self.payload
        if method == _ROLES:
            return self.members
        if method == _DELETE:
            if self.on_delete is not None:
                await self.on_delete()
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        pytest.fail(f"Unexpected method: {method}")

    async def send_claim(self, key="send-fixture"):
        await self.ops.put(BOT, key, peer_id=PEER, method=_SEND,
                           params={"peer_ids": [PEER], "message": "brief notice"},
                           deadline=self.now + 30)
        claim = await self.ops.claim(BOT, ttl_seconds=15, method=_SEND)
        return await self.ops.begin_dispatch(claim)

    async def schedule(self, payload=None):
        dispatch = await self.send_claim()
        assert await self.worker().finish_sent(
            dispatch, sent() if payload is None else payload, chat=self.chat, org_id=9,
            ttl_seconds=5,
        )
        return dispatch

    async def sql(self, sql, params=()):
        conn = await connect(self.path)
        try:
            rows = await conn.execute_fetchall(sql, params)
            await conn.commit()
            return [tuple(row) for row in rows]
        finally:
            await conn.close()

    async def pending(self):
        return await self.sql("SELECT platform, bot_id, message_id, delete_at FROM pending_deletes "
                              "ORDER BY id")

    async def delete_claim(self, *, operations=None, ttl=20):
        return await (operations or self.ops).claim(BOT, ttl_seconds=ttl, method=_DELETE)

    async def journal(self):
        return await self.sql("SELECT group_id, status, attempts FROM vk_operations "
                              "WHERE method = 'messages.delete' ORDER BY rowid")

    async def rebind(self):
        await self.sql("UPDATE chats SET org_id=10 WHERE chat_id=?", (self.chat.chat_id,))


@pytest.fixture
async def fx(tmp_path):
    fx = Fixture(tmp_path / "bot.db")
    conn = await connect(fx.path)
    try:
        await init_db(conn)
    finally:
        await conn.close()
    for bot_id in (BOT, BOT + 1):
        store = await ScopedStore.open(fx.path, bot_id=bot_id)
        try:
            chat = await store.allocate_chat(PEER, "conversation")
            if bot_id == BOT:
                fx.chat = chat
            else:
                fx.other_chat = chat
        finally:
            await store.close()
    await fx.sql("INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id) "
                 "VALUES (9, 'original', 1, 21), (10, 'new', 1, 22)")
    await fx.sql("UPDATE chats SET org_id=9 WHERE platform='vk'")
    return fx


async def test_restart_recovers_only_exact_scope_and_preserves_pending_ids(fx):
    await fx.sql("INSERT INTO pending_deletes(chat_id, message_id, delete_at, created_at) "
                 "VALUES (-100, 5, 106, 1)")
    await fx.sql("INSERT INTO pending_deletes(platform, bot_id, chat_id, message_id, delete_at, "
                 "created_at) VALUES ('vk', 8, ?, 5, 106, 1), ('vk', 7, ?, 17, 106, 1)",
                 (fx.other_chat.chat_id, fx.chat.chat_id))
    dispatch = await fx.schedule()
    assert await fx.pending() == [
        ("telegram", None, CMID, 106), ("vk", BOT + 1, CMID, 106),
        ("vk", BOT, 17, 106), ("vk", BOT, CMID, 106),
    ]
    assert (await fx.ops.get(BOT, dispatch.claim.operation.operation_key)).status == "succeeded"
    assert not await fx.worker().finish_sent(
        dispatch, sent(), chat=fx.chat, org_id=9, ttl_seconds=5,
    )
    assert await fx.delete_claim() is None
    fx.now = 107
    ops = fx.make_ops()  # No process-local ticket or clock reset is needed.
    claim = await fx.delete_claim(operations=ops)
    foreign_ids = (await fx.sql("SELECT id FROM pending_deletes ORDER BY id"))[:3]
    assert await fx.worker(operations=ops, bot_id=BOT + 1).dispatch_claim(claim) is None
    assert await fx.worker(operations=ops).dispatch_claim(claim) is OperationStatus.SUCCEEDED
    assert fx.calls == [
        (_LOOKUP, {"peer_id": PEER, "conversation_message_ids": [CMID]}),
        (_ROLES, {"peer_id": PEER}),
        (_DELETE, {"peer_id": PEER, "cmids": [CMID], "delete_for_all": 1}),
    ]
    assert await fx.sql("SELECT id FROM pending_deletes ORDER BY id") == foreign_ids
    assert await fx.journal() == [(BOT, "succeeded", 1)]
    assert await fx.delete_claim() is None


@pytest.mark.parametrize("result", [
    987, [], sent(peer_id=PEER + 1), sent(conversation_message_id=True),
    sent(conversation_message_id=0), sent(conversation_message_id=2**63),
    sent(message_id=None), sent(error={}), sent() + sent(),
])
async def test_send_requires_exact_peer_and_cmid(fx, result):
    dispatch = await fx.schedule(result)
    assert (await fx.ops.get(BOT, dispatch.claim.operation.operation_key)).status == "unknown"
    assert await fx.pending() == []
    assert await fx.journal() == []


async def test_zero_global_id_is_not_used_as_cmid(fx):
    await fx.schedule(sent(message_id=0))
    fx.payload["items"][0].pop("id")
    fx.result[0].pop("peer_id")  # The response schema allows omitting peer for this call.
    fx.now = 106
    assert await fx.worker().dispatch_claim(await fx.delete_claim()) is OperationStatus.SUCCEEDED
    assert fx.calls[-1][1]["cmids"] == [CMID]


async def test_expiry_at_end_of_grace_never_calls_vk(fx):
    await fx.schedule()
    fx.now = 106 + DELETE_GRACE_SECONDS
    assert await fx.delete_claim() is None
    assert not fx.calls
    assert await fx.pending() == []
    assert await fx.journal() == [(BOT, "failed", 0)]


@pytest.mark.parametrize("reason", ["org", "disabled", "no-grant", "peer", "expired-send"])
async def test_no_intent_if_scope_or_send_fence_was_lost(fx, reason):
    dispatch = await fx.send_claim()
    worker = fx.worker(peers=frozenset() if reason == "peer" else frozenset({PEER}))
    if reason == "org":
        await fx.rebind()
    elif reason == "disabled":
        await fx.sql("UPDATE chats SET enabled=0 WHERE chat_id=?", (fx.chat.chat_id,))
    elif reason == "no-grant":
        fx.allowed = False
    elif reason == "expired-send":
        fx.now += 16
    assert await worker.finish_sent(dispatch, sent(), chat=fx.chat, org_id=9, ttl_seconds=5) is (
        reason != "expired-send"
    )
    assert await fx.pending() == []
    assert await fx.journal() == []


@pytest.mark.parametrize("reason", [
    "author", "service", "other-peer", "other-cmid", "global-id", "empty", "admin-lost",
    "pending-deleted", "scope-race", "grant-revoked", "deadline-after-read",
])
async def test_rechecks_actual_notice_rights_and_durable_scope(fx, reason):
    await fx.schedule()
    fx.now = 106
    claim = await fx.delete_claim()
    row = fx.payload["items"][0]
    match reason:
        case "author":
            row["from_id"] = 47
        case "service":
            row["action"] = {"type": "chat_pin_message"}
        case "other-peer":
            row["peer_id"] += 1
        case "other-cmid":
            row["conversation_message_id"] += 1
        case "global-id":
            row["id"] += 1
        case "empty":
            fx.payload = {"count": 0, "items": []}
        case "admin-lost":
            fx.members["items"][0]["is_admin"] = 0
        case "pending-deleted":
            await fx.sql("DELETE FROM pending_deletes WHERE platform='vk'")
        case "scope-race":
            fx.on_read = fx.rebind
        case "grant-revoked":
            fx.allowed = False
        case "deadline-after-read":
            async def delay():
                fx.now = claim.operation.deadline

            fx.on_read = delay
    await fx.worker().dispatch_claim(claim)
    assert not any(method == _DELETE for method, _ in fx.calls)
    assert await fx.delete_claim() is None
    assert await fx.pending() == []
    assert await fx.journal() == [(BOT, "failed", 0)]


@pytest.mark.parametrize("response", [
    1, {str(CMID): 1}, answer(conversation_message_id=GLOBAL_ID),
    answer(peer_id=PEER + 1), answer(response=True), answer(response=0), answer(error={}),
    answer() + answer(), VkUnknownOutcome(), VkBatchError((VkItemResult(CMID, "applied"),)),
])
async def test_ambiguous_effect_is_unknown_and_never_retried(fx, response):
    await fx.schedule()
    fx.now = 106
    fx.result = response
    assert await fx.worker().dispatch_claim(await fx.delete_claim()) is OperationStatus.UNKNOWN
    assert await fx.pending() == []
    assert await fx.journal() == [(BOT, "unknown", 1)]
    fx.now += 1000
    assert await fx.delete_claim(operations=fx.make_ops()) is None
    assert sum(method == _DELETE for method, _ in fx.calls) == 1


async def test_restart_reclaims_unstarted_but_not_running_and_fences_old_owner(fx):
    await fx.schedule()
    fx.now = 106
    abandoned = await fx.delete_claim(ttl=4)
    fx.now += 4
    ops = fx.make_ops()
    fresh = await fx.delete_claim(operations=ops, ttl=4)
    assert fresh.token != abandoned.token
    assert await fx.worker().dispatch_claim(abandoned) is None
    assert not any(method == _DELETE for method, _ in fx.calls)
    running = await ops.begin_dispatch(fresh)
    assert running is not None
    fx.now += 4
    assert await fx.delete_claim() is None
    assert await fx.pending() == []
    assert await fx.journal() == [(BOT, "unknown", 1)]
    assert not await ops.finish(running.claim, outcome=OperationStatus.SUCCEEDED)


async def test_parallel_claim_gets_each_notice_at_most_once(fx):
    await fx.schedule()
    fx.now = 106
    claim, other = await asyncio.gather(
        fx.delete_claim(), fx.delete_claim(operations=fx.make_ops()),
    )
    assert (claim is None) != (other is None)
    owner = claim or other
    results = await asyncio.gather(*(fx.worker().dispatch_claim(owner) for _ in range(2)))
    assert sorted(result or "none" for result in results) == ["none", "succeeded"]
    assert sum(method == _DELETE for method, _ in fx.calls) == 1


async def test_two_due_items_have_independent_results(fx):
    await fx.schedule()
    dispatch = await fx.send_claim("second-notice")
    assert await fx.worker().finish_sent(
        dispatch, sent(conversation_message_id=CMID + 1, message_id=GLOBAL_ID + 1),
        chat=fx.chat, org_id=9, ttl_seconds=5,
    )
    fx.now = 106
    fx.result = VkUnknownOutcome()
    assert await fx.worker().dispatch_claim(await fx.delete_claim()) is OperationStatus.UNKNOWN
    assert await fx.pending() == [("vk", BOT, CMID + 1, 106)]
    fx.result = answer(conversation_message_id=CMID + 1)
    fx.payload["items"][0].update(conversation_message_id=CMID + 1, id=GLOBAL_ID + 1)
    assert await fx.worker().dispatch_claim(await fx.delete_claim()) is OperationStatus.SUCCEEDED
    assert await fx.pending() == []
    assert await fx.journal() == [(BOT, "unknown", 1), (BOT, "succeeded", 1)]


async def test_cancellation_after_mutation_waits_for_reaper(fx):
    await fx.schedule()
    fx.now = 106
    claim = await fx.delete_claim(ttl=10)
    entered = asyncio.Event()

    async def interrupted():
        entered.set()
        await asyncio.Event().wait()

    fx.on_delete = interrupted
    task = asyncio.create_task(fx.worker().dispatch_claim(claim))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await fx.journal() == [(BOT, "running", 1)]
    fx.now += 10
    assert await fx.delete_claim(operations=fx.make_ops()) is None
    assert await fx.journal() == [(BOT, "unknown", 1)]
    assert await fx.pending() == []


async def test_scope_race_during_mutation_is_not_reported_as_success(fx):
    await fx.schedule()
    fx.now = 106
    fx.on_delete = fx.rebind  # Succeeds only if the DB write lock is not held over HTTP.
    assert await fx.worker().dispatch_claim(await fx.delete_claim()) is OperationStatus.UNKNOWN
    assert await fx.journal() == [(BOT, "unknown", 1)]
    assert await fx.pending() == []


async def test_send_completion_and_cleanup_insert_roll_back_together(fx):
    dispatch = await fx.send_claim()
    await fx.sql("CREATE TRIGGER blocked BEFORE INSERT ON pending_deletes "
                 "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    with pytest.raises(sqlite3.IntegrityError, match="fixture"):
        await fx.worker().finish_sent(dispatch, sent(), chat=fx.chat, org_id=9, ttl_seconds=5)
    op = await fx.ops.get(BOT, dispatch.claim.operation.operation_key)
    assert op.status is OperationStatus.RUNNING
    assert await fx.pending() == []
    assert await fx.journal() == []
