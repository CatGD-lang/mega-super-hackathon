"""Живой PG-тест ``sync_outbox`` в одноразовой схеме.

Без ``SHIELD_PG_DSN`` файл целиком скипается. При наличии DSN создаётся
случайная схема, в неё через настоящий :func:`migrate` накатываются baseline,
``001_event_bot_id`` и ``002_sync_outbox``; проверяются реальные транзакции,
уникальный ключ, ``FOR SHARE``, per-bot claim, истечение/перехват lease и
ограниченное восстановление с аудитом.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from app.db.pg.migrate import migrate
from app.db.pg.sync_outbox import EnqueueError, PgSyncDeleteStore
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
            VALUES ($1, $2, $3, $4, 'allow', $5)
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
    done = await store.complete(first.action.id, reclaimed[0].lease_id, "deleted")
    assert done is not None and done.status == "done" and done.result == "deleted"
    assert (
        await conn.fetchval("SELECT count(*) FROM sync_action_audit WHERE phase = 'succeeded'") == 1
    )
    assert await store.claim(bot_id=11) == []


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
