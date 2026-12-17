import asyncio
import sqlite3
from dataclasses import replace

import pytest

from app.db.database import connect, init_db
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.db.vk_storage.scoped import MessageRef, ScopedStore, UserRef
from app.vk.domain.effects import EffectCapabilities, EffectStatus, SanctionExecutor, SanctionIntent
from app.vk.transport.errors import VkFatalApiError, VkTransientApiError, VkUnknownOutcome

PEER = 2_000_000_042
BOT = 101
TARGET = UserRef("vk", 19)
ACTOR = UserRef("vk", 18)
DELETE = "messages.delete"
KICK = "messages.removeChatUser"


class VK:
    rows = (
        {"member_id": -BOT, "is_admin": True}, {"member_id": 18, "is_owner": True},
        {"member_id": 19, "is_admin": False, "is_owner": False, "can_kick": True},
    )
    message = {"peer_id": PEER, "conversation_message_id": 25, "from_id": 19}
    reply = [{"conversation_message_id": 25, "peer_id": PEER, "response": 1}]

    def __init__(self):
        self.writes = []

    async def call(self, method, params):
        if method == "messages.getConversationMembers":
            assert params["peer_id"] == PEER
            return {"count": len(self.rows), "items": list(self.rows)}
        if method == "messages.getByConversationMessageId":
            assert params == {"peer_id": PEER, "conversation_message_ids": [25]}
            return {"count": 1, "items": [self.message]}
        self.writes.append((method, params))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply


@pytest.fixture
async def setup(tmp_path):
    path = tmp_path / "vk.db"
    conn = await connect(path)
    store = None
    try:
        await init_db(conn)
        store = await ScopedStore.open(path, bot_id=BOT)
        chat = await store.allocate_chat(PEER, "conversation")
        await conn.execute(
            "INSERT INTO portal_orgs(id, owner_telegram_id, name, created_at) "
            "VALUES (1, 1, 'x', 1)",
        )
        await conn.execute(
            "UPDATE chats SET org_id = 1, enabled = 1, mode = 'auto' WHERE chat_id = ?",
            (chat.chat_id,),
        )
        await conn.commit()
        now = [100.0]
        def clock():
            return now[0]

        journal = SQLiteOperations(path, clock=clock)
        vk = VK()
        executor = SanctionExecutor(
            vk, store, journal, clock=clock,
            capabilities=lambda ref: EffectCapabilities(ref == chat, ref == chat, ref == chat),
        )
        yield conn, store, chat, journal, vk, executor, now
    finally:
        if store is not None:
            await store.close()
        await conn.close()


async def enqueue_delete(executor, chat):
    return await executor.enqueue_delete(MessageRef(chat, 25), TARGET, source_id="delivery")


async def test_closed_default_and_foreign_intent_is_not_consumed(setup):
    _, store, chat, ops, vk, executor, _ = setup
    closed = SanctionExecutor(vk, store, ops)
    assert (await enqueue_delete(closed, chat)).status is EffectStatus.UNSUPPORTED
    assert await ops.claim(BOT, ttl_seconds=30) is None
    await ops.put(BOT, "send", peer_id=PEER, method="messages.send",
                  params={"peer_id": PEER, "message": "test"}, deadline=200)
    result = await enqueue_delete(executor, chat)
    foreign = await ops.claim(BOT, ttl_seconds=30)
    assert foreign.operation.method == "messages.send"
    assert (await executor.dispatch_claim(foreign, result.intent)).status is EffectStatus.DENIED
    assert (await ops.get(BOT, "send")).status is OperationStatus.CLAIMED
    assert not vk.writes


@pytest.mark.parametrize(("reply", "expected", "persisted"), [
    ([{"conversation_message_id": 25, "response": 1}], EffectStatus.APPLIED, "succeeded"),
    ([{"conversation_message_id": 25, "response": True}], EffectStatus.UNKNOWN, "unknown"),
    ([{"conversation_message_id": 26, "response": 1}], EffectStatus.UNKNOWN, "unknown"),
    ([{"conversation_message_id": 25, "peer_id": 18, "response": 1}],
     EffectStatus.UNKNOWN, "unknown"),
    (VkUnknownOutcome(), EffectStatus.UNKNOWN, "unknown"),
])
async def test_delete_confirmation_is_specific_to_cmid(setup, reply, expected, persisted):
    _, _, chat, ops, vk, executor, _ = setup
    vk.reply = reply
    queued = await enqueue_delete(executor, chat)
    assert queued.status is EffectStatus.QUEUED
    claim = await ops.claim(BOT, ttl_seconds=30)
    assert (await executor.dispatch_claim(claim, queued.intent)).status is expected
    assert (await ops.get(BOT, queued.intent.key)).status.value == persisted
    assert (await enqueue_delete(executor, chat)).status is expected
    assert (await executor.dispatch_claim(claim, queued.intent)).status is EffectStatus.UNKNOWN
    assert vk.writes == [(DELETE, {"peer_id": PEER, "cmids": [25], "delete_for_all": 1})]


@pytest.mark.parametrize("change", ["rights", "author", "org", "key", "expired", "mode"])
async def test_dispatch_rechecks_scope_rights_and_target(setup, change):
    conn, store, chat, ops, vk, executor, now = setup
    queued = await enqueue_delete(executor, chat)
    claim = await ops.claim(BOT, ttl_seconds=5)
    intent = queued.intent
    if change == "rights":
        vk.rows = vk.rows[1:]
    elif change == "author":
        vk.message = {**vk.message, "from_id": 18}
    elif change == "org":
        await conn.execute("UPDATE chats SET org_id = NULL WHERE chat_id = ?", (chat.chat_id,))
        await conn.commit()
    elif change == "key":
        intent = replace(intent, source_id="another delivery")
    elif change == "mode":
        await store.update_chat(chat, mode="review")
    else:
        now[0] += 6
    expected = EffectStatus.UNKNOWN if change == "expired" else EffectStatus.DENIED
    assert (await executor.dispatch_claim(claim, intent)).status is expected
    assert not vk.writes


async def test_claim_wire_requires_exact_types(setup):
    _, _, chat, ops, vk, executor, _ = setup
    queued = await enqueue_delete(executor, chat)
    claim = await ops.claim(BOT, ttl_seconds=5)
    # Simulate a mismatched dispatch request returned by the operation port.
    original = ops.begin_dispatch

    async def wrong_wire(claim, **kwargs):
        request = await original(claim, **kwargs)
        return replace(request, params_json=request.params_json.replace(
            '"delete_for_all":1', '"delete_for_all":true',
        ))

    ops.begin_dispatch = wrong_wire
    assert (await executor.dispatch_claim(claim, queued.intent)).status is EffectStatus.DENIED
    assert not vk.writes


async def test_kick_retries_explicit_rejection_but_absence_is_not_success(setup):
    _, _, chat, ops, vk, executor, now = setup
    queued = await executor.enqueue_kick(chat, TARGET, source_id="command", actor=ACTOR)
    vk.reply = VkTransientApiError(6)
    claim = await ops.claim(BOT, ttl_seconds=5)
    assert (await executor.dispatch_claim(claim, queued.intent)).status is EffectStatus.RETRYABLE
    assert await ops.claim(BOT, ttl_seconds=5) is None
    now[0] += 4
    vk.reply = VkFatalApiError(935)
    claim = await ops.claim(BOT, ttl_seconds=5)
    assert (await executor.dispatch_claim(claim, queued.intent)).status is EffectStatus.NOT_FOUND
    assert (await ops.get(BOT, queued.intent.key)).status is OperationStatus.FAILED
    assert vk.writes == [(KICK, {"chat_id": 42, "member_id": 19})] * 2


async def test_cancelled_dispatch_becomes_unknown_and_is_never_replayed(setup):
    _, _, chat, ops, vk, executor, now = setup
    queued = await enqueue_delete(executor, chat)
    claim = await ops.claim(BOT, ttl_seconds=5)
    vk.reply = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await executor.dispatch_claim(claim, queued.intent)
    assert (await ops.get(BOT, queued.intent.key)).status is OperationStatus.RUNNING
    now[0] += 6
    assert await ops.claim(BOT, ttl_seconds=5) is None
    assert (await enqueue_delete(executor, chat)).status is EffectStatus.UNKNOWN
    assert len(vk.writes) == 1


async def test_recovered_intent_keeps_local_commit_and_reclaims_only_before_dispatch(setup):
    _, store, chat, ops, vk, _, now = setup
    source = "delivery-held-out-of-journal"
    intent = SanctionIntent(source, chat, 1, TARGET, ACTOR)

    def record(conn, stamp, *, abort=False):
        conn.execute("UPDATE chats SET title = 'changed' WHERE chat_id = ?", (chat.chat_id,))
        operation = intent.persist(conn, stamp, deadline=1000)
        if abort:
            raise sqlite3.IntegrityError("fixture rollback")
        return operation

    with pytest.raises(sqlite3.IntegrityError):
        await ops._run(lambda conn, stamp: record(conn, stamp, abort=True))
    assert await ops.get(BOT, intent.key) is None
    assert (await store.get_chat(chat)).title != "changed"

    row = await ops._run(record)
    assert row.deadline == now[0] + 120
    assert source not in row.operation_key
    assert (await store.get_chat(chat)).title == "changed"
    original = await ops.claim(BOT, ttl_seconds=5, method=KICK)
    now[0] += 6

    # Fresh worker has no in-memory intent and cannot consume the expired reservation.
    restarted = SanctionExecutor(
        vk, store, ops, clock=lambda: now[0], capabilities=lambda _: EffectCapabilities(kick=True),
    )
    assert (await restarted.dispatch_claim(original)).status is EffectStatus.UNKNOWN
    assert not vk.writes
    current = await ops.claim(BOT, ttl_seconds=5, method=KICK)
    assert current.token != original.token
    vk.reply = 1
    assert (await restarted.dispatch_claim(current)).status is EffectStatus.APPLIED
    assert vk.writes == [(KICK, {"chat_id": 42, "member_id": 19})]


@pytest.mark.parametrize("corrupt", ["group", "peer", "method", "noncanonical", "legacy"])
async def test_recovery_rejects_mismatched_context(setup, corrupt):
    _, _, chat, ops, vk, executor, _ = setup
    await enqueue_delete(executor, chat)
    claim = await ops.claim(BOT, ttl_seconds=30)
    row = claim.operation
    fields = row.operation_key.split(":")
    fields[1] = "0" + fields[1]
    changes = {
        "group": {"group_id": BOT + 1}, "peer": {"peer_id": PEER + 1},
        "method": {"method": KICK}, "noncanonical": {"operation_key": ":".join(fields)},
        "legacy": {"operation_key": "a" * 64},
    }
    assert SanctionIntent.recover(replace(row, **changes[corrupt])) is None
    assert not vk.writes
