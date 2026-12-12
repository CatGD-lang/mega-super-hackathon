"""Живой PG-тест ``sync_outbox`` в одноразовой схеме.

Без ``SHIELD_PG_DSN`` файл целиком скипается. При наличии DSN создаётся
случайная схема и накатываются все миграции. Проверяются реальные транзакции,
per-bot claim, истечение/перехват lease и durable execution hold.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from app.db.pg.migrate import migrate
from app.db.pg.sync_outbox import EnqueueError, PgSyncDeleteStore, SyncAction
from tests.pg_support import PG_DSN, available

requires_pg = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")
COMMAND_TIMEOUT = 300.0
ORG = 5
OTHER_ORG = 6


class SingleConnPool:
    """Пул-обёртка: ``migrate`` получает то же соединение с нужным search_path."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Any]:
        yield self.conn


async def _chat(conn: Any, chat_id: int, org_id: int) -> None:
    now = int(time.time())
    await conn.execute(
        "INSERT INTO chats (chat_id, org_id, created_at, updated_at) VALUES ($1, $2, $3, $3)",
        chat_id,
        org_id,
        now,
    )


async def _event(
    conn: Any,
    *,
    chat_id: int,
    org_id: int,
    bot_id: int | None,
    message_id: int | None,
    created_at: int,
) -> int:
    return int(
        await conn.fetchval(
            """
            INSERT INTO events (chat_id, org_id, bot_id, message_id, verdict, created_at)
            VALUES ($1, $2, $3, $4, 'review', $5)
            RETURNING id
            """,
            chat_id,
            org_id,
            bot_id,
            message_id,
            created_at,
        )
    )


@pytest_asyncio.fixture
async def isolated() -> AsyncIterator[Any]:
    """Соединение в одноразовой схеме; все версии миграций применяет migrate()."""
    conn = await asyncpg.connect(PG_DSN, command_timeout=COMMAND_TIMEOUT)
    schema = f"shield_delete_{uuid.uuid4().hex[:12]}"
    quoted = f'"{schema}"'
    try:
        await conn.execute(f"CREATE SCHEMA {quoted}")
        await conn.execute(f"SET search_path TO {quoted}")
        await migrate(pool=SingleConnPool(conn))
        yield conn
    finally:
        try:
            await conn.execute("RESET search_path")
            await conn.execute(f"DROP SCHEMA IF EXISTS {quoted} CASCADE")
        finally:
            await conn.close()


@requires_pg
async def test_migrate_enqueue_dedup_foreign_and_null_scope(isolated: Any) -> None:
    conn = isolated
    store = PgSyncDeleteStore(conn)
    ts = int(time.time())
    await _chat(conn, -100, ORG)
    await _chat(conn, -200, OTHER_ORG)
    event_id = await _event(conn, chat_id=-100, org_id=ORG, bot_id=11, message_id=77, created_at=ts)

    first = await store.enqueue(
        org_id=ORG, event_id=event_id, event_created_at=ts, actor_id=9, request_id="r1"
    )
    assert first.created is True
    assert (first.action.bot_id, first.action.chat_id, first.action.message_id) == (
        11,
        -100,
        77,
    )
    assert first.action.public_status == "queued"

    duplicate = await store.enqueue(
        org_id=ORG, event_id=event_id, event_created_at=ts, actor_id=9, request_id="r2"
    )
    assert duplicate.created is False
    assert duplicate.action.id == first.action.id
    assert await conn.fetchval("SELECT count(*) FROM sync_outbox") == 1
    assert (
        await conn.fetchval("SELECT count(*) FROM sync_action_audit WHERE phase = 'accepted'") == 1
    )

    foreign = await _event(
        conn, chat_id=-200, org_id=OTHER_ORG, bot_id=11, message_id=78, created_at=ts + 1
    )
    with pytest.raises(EnqueueError) as caught:
        await store.enqueue(org_id=ORG, event_id=foreign, event_created_at=ts + 1)
    assert caught.value.code == "not_found"

    no_bot = await _event(
        conn, chat_id=-100, org_id=ORG, bot_id=None, message_id=79, created_at=ts + 2
    )
    with pytest.raises(EnqueueError) as caught:
        await store.enqueue(org_id=ORG, event_id=no_bot, event_created_at=ts + 2)
    assert caught.value.code == "bot_unresolved"

    no_message = await _event(
        conn, chat_id=-100, org_id=ORG, bot_id=11, message_id=None, created_at=ts + 3
    )
    with pytest.raises(EnqueueError) as caught:
        await store.enqueue(org_id=ORG, event_id=no_message, event_created_at=ts + 3)
    assert caught.value.code == "message_missing"

    moved = await _event(
        conn, chat_id=-200, org_id=ORG, bot_id=11, message_id=80, created_at=ts + 4
    )
    with pytest.raises(EnqueueError) as caught:
        await store.enqueue(org_id=ORG, event_id=moved, event_created_at=ts + 4)
    assert caught.value.code == "chat_moved"
    assert await conn.fetchval("SELECT count(*) FROM sync_outbox") == 1


@requires_pg
async def test_per_bot_claim_expiry_fence_and_reclaim(isolated: Any) -> None:
    conn = isolated
    store = PgSyncDeleteStore(conn, max_attempts=5)
    ts = int(time.time())
    await _chat(conn, -100, ORG)
    await _chat(conn, -200, OTHER_ORG)
    first = await store.enqueue(
        org_id=ORG,
        event_id=await _event(
            conn, chat_id=-100, org_id=ORG, bot_id=11, message_id=1, created_at=ts
        ),
        event_created_at=ts,
    )
    second = await store.enqueue(
        org_id=OTHER_ORG,
        event_id=await _event(
            conn, chat_id=-200, org_id=OTHER_ORG, bot_id=22, message_id=2, created_at=ts + 1
        ),
        event_created_at=ts + 1,
    )

    claimed_a = await store.claim(bot_id=11)
    assert [item.id for item in claimed_a] == [first.action.id]
    assert claimed_a[0].attempts == 1 and claimed_a[0].lease_id is not None
    claimed_b = await store.claim(bot_id=22)
    assert [item.id for item in claimed_b] == [second.action.id]

    stale_lease = claimed_a[0].lease_id
    await conn.execute("UPDATE sync_outbox SET lease_expires_at = 1 WHERE id = $1", first.action.id)
    reclaimed = await store.claim(bot_id=11)
    assert [item.id for item in reclaimed] == [first.action.id]
    assert reclaimed[0].attempts == 2
    assert reclaimed[0].lease_id != stale_lease

    assert await store.complete(first.action.id, stale_lease, "deleted") is None
    assert (
        await conn.fetchval("SELECT count(*) FROM sync_action_audit WHERE phase = 'succeeded'") == 0
    )
    assert await store.complete(first.action.id, reclaimed[0].lease_id, "deleted") is None
    assert await store.begin_execution(first.action.id, reclaimed[0].lease_id)
    done = await store.complete(first.action.id, reclaimed[0].lease_id, "deleted")
    assert done is not None and done.status == "done" and done.result == "deleted"
    assert (
        await conn.fetchval("SELECT count(*) FROM sync_action_audit WHERE phase = 'succeeded'") == 1
    )
    assert await store.claim(bot_id=11) == []


async def _claimed(conn: Any) -> tuple[PgSyncDeleteStore, SyncAction]:
    store = PgSyncDeleteStore(conn)
    ts = int(time.time())
    await _chat(conn, -100, ORG)
    event_id = await _event(conn, chat_id=-100, org_id=ORG, bot_id=11, message_id=5, created_at=ts)
    await store.enqueue(org_id=ORG, event_id=event_id, event_created_at=ts)
    return store, (await store.claim(bot_id=11))[0]


@asynccontextmanager
async def _peer(conn: Any) -> AsyncIterator[Any]:
    schema = await conn.fetchval("SELECT current_schema()")
    peer = await asyncpg.connect(
        PG_DSN, command_timeout=10, server_settings={"search_path": schema}
    )
    try:
        yield peer
    finally:
        await peer.close()


_MOVE = "UPDATE chats SET org_id = 6 WHERE chat_id = -100"


@requires_pg
@pytest.mark.parametrize("result", ["deleted", "already_absent"])
async def test_confirmed_completion_releases_chat(isolated: Any, result: str) -> None:
    store, action = await _claimed(isolated)
    assert await store.begin_execution(action.id, action.lease_id)
    assert not await store.begin_execution(action.id, action.lease_id)
    assert await store.defer(action.id, action.lease_id, 0) is None
    await isolated.execute("UPDATE chats SET title = 'renamed' WHERE chat_id = -100")
    blocked = (
        _MOVE,
        "UPDATE chats SET chat_id = -300",
        "DELETE FROM chats",
        "TRUNCATE chats CASCADE",
    )
    for sql in blocked:
        with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError, match="execution hold"):
            await isolated.execute(sql)

    # Ошибка аудита откатывает и переход состояния, и снятие permit.
    await isolated.execute(
        "ALTER TABLE sync_action_audit ADD CONSTRAINT deny_success CHECK (phase <> 'succeeded')"
    )
    with pytest.raises(RuntimeError, match="CheckViolationError"):
        await store.complete(action.id, action.lease_id, result)
    with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
        await isolated.execute(_MOVE)
    await isolated.execute("ALTER TABLE sync_action_audit DROP CONSTRAINT deny_success")
    assert (await store.complete(action.id, action.lease_id, result)).status == "done"
    assert await isolated.execute(_MOVE) == "UPDATE 1"


@requires_pg
@pytest.mark.parametrize("failure", ["timeout", "retry", "fail"])
async def test_uncertain_execution_never_allows_takeover(isolated: Any, failure: str) -> None:
    store, action = await _claimed(isolated)
    assert await store.begin_execution(action.id, action.lease_id)
    if failure == "timeout":
        await isolated.execute(
            "UPDATE sync_outbox SET lease_expires_at = 1 WHERE id = $1", action.id
        )
        assert await store.complete(action.id, action.lease_id, "deleted") is None
        assert await store.fail(action.id, action.lease_id, "rejected", release_hold=True) is None
    elif failure == "retry":
        assert (await store.retry(action.id, action.lease_id, "network", 0)).status == "dead"
    else:
        assert (await store.fail(action.id, action.lease_id, "unconfirmed")).status == "dead"
    async with _peer(isolated) as peer:
        other = PgSyncDeleteStore(peer)
        assert await other.claim(bot_id=11) == []
        assert await other.requeue_failed(ORG, action.id) is None
        assert not await other.begin_execution(action.id, str(uuid.uuid4()))
        assert await other.complete(action.id, action.lease_id, "already_absent") is None
        assert await other.claim(bot_id=11) == []
        with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
            await peer.execute(_MOVE)
    assert (
        await isolated.fetchval("SELECT execution_lease_id::text FROM sync_outbox")
        == action.lease_id
    )
    assert await isolated.fetchval("SELECT status FROM sync_outbox") == "dead"
    audit = await isolated.fetch(
        "SELECT reason_code, attempt FROM sync_action_audit WHERE phase = 'failed'"
    )
    assert [(row[0], row[1]) for row in audit] == [
        (
            {"timeout": "timeout", "retry": "network", "fail": "unconfirmed"}[failure],
            1,
        )
    ]


@requires_pg
@pytest.mark.parametrize("retry", [True, False])
async def test_confirmed_rejection_releases_only_own_permit(isolated: Any, retry: bool) -> None:
    store, action = await _claimed(isolated)
    assert await store.begin_execution(action.id, action.lease_id)
    stale = str(uuid.uuid4())
    assert await store.retry(action.id, stale, "flood_wait", 0, release_hold=True) is None
    assert await store.fail(action.id, stale, "rejected", release_hold=True) is None
    if retry:
        new = await store.retry(action.id, action.lease_id, "flood_wait", 0, release_hold=True)
        assert new.status == "pending"
    else:
        new = await store.fail(action.id, action.lease_id, "rejected", release_hold=True)
        assert new.status == "dead"
        assert await store.requeue_failed(ORG, action.id) is not None

    assert await isolated.execute(_MOVE) == "UPDATE 1"
    new = (await store.claim(bot_id=11))[0]
    assert new.lease_id != action.lease_id
    assert not await store.begin_execution(new.id, new.lease_id)
    assert (await store.get(ORG, action.id)).last_error_code == "chat_moved"
    assert await isolated.fetchval("SELECT status FROM sync_outbox") == "dead"
    assert await isolated.fetchval("SELECT execution_lease_id FROM sync_outbox") is None


class _PauseAfterChatWrite:
    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.locked = asyncio.Event()
        self.resume = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self.conn, name)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        value = await self.conn.fetchval(sql, *args)
        if sql.lstrip().startswith("UPDATE chats"):
            self.locked.set()
            await asyncio.wait_for(self.resume.wait(), timeout=10)
        return value


async def _wait_for_block(observer: Any, blocker: int, waiter: int) -> None:
    while not await observer.fetchval("SELECT $1 = ANY(pg_blocking_pids($2))", blocker, waiter):
        await asyncio.sleep(0.01)


@requires_pg
async def test_transfer_wins_chat_lock_and_denies_permit(isolated: Any) -> None:
    store, action = await _claimed(isolated)
    async with _peer(isolated) as owner, _peer(isolated) as observer:
        async with owner.transaction():
            assert await owner.execute(_MOVE) == "UPDATE 1"
            permit = asyncio.create_task(store.begin_execution(action.id, action.lease_id))
            try:
                await asyncio.wait_for(
                    _wait_for_block(observer, owner.get_server_pid(), isolated.get_server_pid()),
                    timeout=5,
                )
            except BaseException:
                permit.cancel()
                await asyncio.gather(permit, return_exceptions=True)
                raise
        assert not await asyncio.wait_for(permit, timeout=5)

    row = await store.get(ORG, action.id)
    assert (row.status, row.last_error_code) == ("dead", "chat_moved")
    assert await isolated.fetchval("SELECT execution_lease_id FROM sync_outbox") is None


@requires_pg
@pytest.mark.parametrize("isolation", ["read_committed", "repeatable_read", "serializable"])
async def test_blocked_transfer_cannot_miss_committed_hold(isolated: Any, isolation: str) -> None:
    _, action = await _claimed(isolated)
    pause = _PauseAfterChatWrite(isolated)
    async with _peer(isolated) as owner, _peer(isolated) as observer:
        permit = asyncio.create_task(
            PgSyncDeleteStore(pause).begin_execution(action.id, action.lease_id)
        )
        try:
            await asyncio.wait_for(pause.locked.wait(), timeout=5)
            with pytest.raises(asyncpg.PostgresError) as caught:
                async with owner.transaction(isolation=isolation):
                    move = asyncio.create_task(owner.execute(_MOVE))
                    try:
                        await asyncio.wait_for(
                            _wait_for_block(
                                observer, isolated.get_server_pid(), owner.get_server_pid()
                            ),
                            timeout=5,
                        )
                    finally:
                        pause.resume.set()
                        await move
            assert caught.value.sqlstate == ("55000" if isolation == "read_committed" else "40001")
        finally:
            pause.resume.set()
            assert await permit
    assert await isolated.fetchval("SELECT org_id FROM chats") == ORG


@requires_pg
async def test_exhausted_lease_is_dead_lettered_with_audit(isolated: Any) -> None:
    conn = isolated
    store = PgSyncDeleteStore(conn, max_attempts=2)
    ts = int(time.time())
    await _chat(conn, -100, ORG)
    event_id = await _event(conn, chat_id=-100, org_id=ORG, bot_id=11, message_id=5, created_at=ts)
    queued = await store.enqueue(org_id=ORG, event_id=event_id, event_created_at=ts)
    action = queued.action
    first = (await store.claim(bot_id=11))[0]
    await conn.execute("UPDATE sync_outbox SET lease_expires_at = 1 WHERE id = $1", action.id)
    second = (await store.claim(bot_id=11))[0]
    assert second.attempts == 2 and second.lease_id != first.lease_id
    await conn.execute("UPDATE sync_outbox SET lease_expires_at = 1 WHERE id = $1", action.id)

    assert await store.claim(bot_id=11) == []
    row = await conn.fetchrow(
        """
        SELECT status, attempts, lease_id, last_error_code, finished_at
        FROM sync_outbox WHERE id = $1
        """,
        action.id,
    )
    assert row["status"] == "dead"
    assert row["attempts"] == 2
    assert row["lease_id"] is None
    assert row["last_error_code"] == "timeout"
    assert row["finished_at"] is not None
    audit = await conn.fetchrow(
        """
        SELECT phase, from_status, to_status, reason_code, attempt
        FROM sync_action_audit WHERE action_id = $1 AND phase = 'failed'
        """,
        action.id,
    )
    assert dict(audit) == {
        "phase": "failed",
        "from_status": "running",
        "to_status": "dead",
        "reason_code": "timeout",
        "attempt": 2,
    }
    assert await store.claim(bot_id=11) == []
