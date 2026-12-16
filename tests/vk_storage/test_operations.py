from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from app.db.vk_storage import operations
from app.db.vk_storage.ingress import MIN_RETENTION_SECONDS, SQLiteInbox
from app.db.vk_storage.operations import OperationConflict, OperationStatus, SQLiteOperations
from app.vk.transport.events import Delivery, IncomingMessage
from app.vk.transport.inbox import CommitResult, PollCommit, PollCursor


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def storage(db, tmp_path):
    clock = Clock()
    path = tmp_path / "test.db"
    return SQLiteOperations(path, clock=clock), path, clock


async def send(store, key="send", *, group=1, peer=23, body="fixture", **options):
    return await store.put(group, key, peer_id=peer, method="messages.send",
                           params={"peer_ids": [peer], "message": body},
                           **({"deadline": 150} | options))


async def test_intent_dedup_and_random_id_collisions_are_scoped(storage, monkeypatch):
    ops, path, clock = storage
    # First allocation, colliding second allocation, then same ID in other scopes.
    candidates = iter((0, 0, 2**32 - 2, 0, 0))
    monkeypatch.setattr(operations.secrets, "randbelow", lambda _: next(candidates))
    key = operations.operation_key("button", "actor:event", "send", 23)
    a, replay = await asyncio.gather(send(ops, key), send(ops, key))
    assert a == replay and a.random_id == -2**31
    b = SQLiteOperations(path, clock=clock)
    assert await send(b, key, deadline=120) == a
    with pytest.raises(OperationConflict):
        await send(b, key, body="changed")
    with pytest.raises(OperationConflict):
        await send(b, key, peer=24)
    assert (await send(b, "another")).random_id == 2**31 - 1
    assert (await send(b, key, group=2)).random_id == a.random_id
    assert (await send(b, "other-peer", peer=24)).random_id == a.random_id
    assert await b.get(3, key) is None
    with pytest.raises(ValueError, match="peer scope"):
        await b.put(1, "bad", peer_id=23, method="messages.send",
                    params={"peer_ids": [23, 24], "message": "bad scope"}, deadline=150)
    with pytest.raises(ValueError, match="parameter"):
        await b.put(1, "bad", peer_id=23, method="messages.send",
                    params={"peer_id": 23, "access_token": "fixture"}, deadline=150)
    with pytest.raises(ValueError, match="chat scope"):
        await b.put(1, "bad", peer_id=2000000123, method="messages.removeChatUser",
                    params={"chat_id": 124, "member_id": 10}, deadline=150)


async def test_restart_reclaims_only_proven_unstarted_and_fences_old_dispatch(storage):
    a, path, clock = storage
    original = await send(a, not_before=102)
    await send(a, group=2)
    assert await a.claim(1, ttl_seconds=3) is None
    clock.now += 2
    b = SQLiteOperations(path, clock=clock)
    claims = await asyncio.gather(a.claim(1, ttl_seconds=3), b.claim(1, ttl_seconds=3))
    first, = [claim for claim in claims if claim is not None]
    assert first.operation.status is OperationStatus.CLAIMED
    assert not await a.finish(first, outcome=OperationStatus.SUCCEEDED)
    foreign = replace(first, operation=replace(first.operation, group_id=2))
    assert await b.begin_dispatch(foreign) is None
    clock.now += 3
    assert await b.begin_dispatch(first) is None
    fresh = await b.claim(1, ttl_seconds=3)
    assert fresh.token != first.token and fresh.operation.attempts == 0
    assert not await a.release_claim(first)
    assert await b.release_claim(fresh)
    next_claim = await b.claim(1, ttl_seconds=3)
    assert next_claim.token != fresh.token
    dispatch = await b.begin_dispatch(next_claim)
    assert dispatch.params == {
        "peer_ids": [23], "message": "fixture", "random_id": original.random_id,
    }
    assert dispatch.claim.operation.attempts == 1
    assert await a.begin_dispatch(next_claim) is None
    assert not await a.release_claim(next_claim)
    clock.now += 3
    restarted = SQLiteOperations(path, clock=clock)
    assert not await restarted.finish(dispatch.claim, outcome=OperationStatus.SUCCEEDED)
    assert not await restarted.retry_not_accepted(dispatch.claim, delay_seconds=1)
    assert await restarted.claim(1, ttl_seconds=3) is None
    assert (await restarted.get(1, "send")).status is OperationStatus.UNKNOWN
    assert (await restarted.claim(2, ttl_seconds=3)).operation.group_id == 2
    assert (await send(restarted)).random_id == original.random_id
    assert await restarted.reconcile(1, "send", outcome=OperationStatus.SUCCEEDED)
    assert not await restarted.reconcile(1, "send", outcome=OperationStatus.FAILED)


async def test_known_non_acceptance_preserves_wire_request_and_obeys_deadline_and_budget(storage):
    ops, _, clock = storage
    await send(ops, max_attempts=2, deadline=120)
    first = await ops.begin_dispatch(await ops.claim(1, ttl_seconds=5))
    assert await ops.retry_not_accepted(first.claim, delay_seconds=4)
    assert not await ops.retry_not_accepted(first.claim, delay_seconds=4)
    assert await ops.claim(1, ttl_seconds=5) is None
    clock.now += 4
    second = await ops.begin_dispatch(await ops.claim(1, ttl_seconds=5))
    assert second.params == first.params and second.claim.operation.attempts == 2
    assert not await ops.finish(first.claim, outcome=OperationStatus.SUCCEEDED)
    assert await ops.retry_not_accepted(second.claim, delay_seconds=1)
    assert (await ops.get(1, "send")).status is OperationStatus.FAILED
    await send(ops, "deadline", deadline=106)
    claim = await ops.claim(1, ttl_seconds=1000)
    assert claim.expires_at == claim.operation.deadline
    clock.now = 106
    assert await ops.begin_dispatch(claim) is None
    await ops.reap(1)
    assert (await ops.get(1, "deadline")).status is OperationStatus.FAILED
    assert await ops.claim(1, ttl_seconds=5) is None


async def test_retention_preserves_unknown_and_live_intents_until_resolution(storage, db):
    ops, _, clock = storage
    await send(ops, "done")
    first = await ops.begin_dispatch(await ops.claim(1, ttl_seconds=10))
    assert await ops.finish(first.claim, outcome=OperationStatus.SUCCEEDED)
    await send(ops, "ambiguous")
    second = await ops.begin_dispatch(await ops.claim(1, ttl_seconds=10))
    assert await ops.finish(second.claim, outcome=OperationStatus.UNKNOWN)
    assert await ops.claim(1, ttl_seconds=10) is None
    await send(ops, "future", not_before=clock.now + MIN_RETENTION_SECONDS + 1,
               deadline=clock.now + MIN_RETENTION_SECONDS + 20)
    rows = await db.execute_fetchall("SELECT operation_key, params_json FROM vk_operations")
    assert dict((row[0], row[1]) for row in rows)["done"] is None
    clock.now += MIN_RETENTION_SECONDS - 1
    assert await ops.prune(1) == 0
    clock.now += 1
    assert await ops.prune(2) == 0
    assert await ops.prune(1) == 1
    assert await ops.get(1, "done") is None
    assert (await ops.get(1, "ambiguous")).status is OperationStatus.UNKNOWN
    assert (await ops.get(1, "future")).status is OperationStatus.QUEUED
    assert await ops.reconcile(1, "ambiguous", outcome=OperationStatus.FAILED)
    assert await ops.prune(1) == 0


async def test_intent_can_share_inbox_ack_transaction_and_roll_back(storage):
    ops, path, clock = storage
    inbox = SQLiteInbox(path, clock=clock)
    lease = await inbox.acquire(1, ttl_seconds=15)
    event = IncomingMessage(bot_id=1, native_peer_id=23, native_author_id=10)
    change = PollCommit(PollCursor(), "1", (Delivery("source", 23, event),))
    assert await inbox.commit(lease, change) is CommitResult.COMMITTED
    claim = await inbox.claim(1, ttl_seconds=10)

    def complete(conn):
        conn.execute("BEGIN IMMEDIATE")
        assert inbox.finish_in_transaction(conn, clock.now, claim)
        ops.put_in_transaction(conn, clock.now, 1, "effect", peer_id=23, method="messages.unpin",
                               params={"peer_id": 23}, deadline=120)

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        with pytest.raises(RuntimeError, match="simulated"), conn:
            complete(conn)
            raise RuntimeError("simulated fault")
        assert await ops.get(1, "effect") is None
        assert await inbox.claim(1, ttl_seconds=10) is None  # original claim still valid
        with conn:
            complete(conn)
    assert (await ops.get(1, "effect")).status is OperationStatus.QUEUED
    assert not await inbox.finish(claim)
