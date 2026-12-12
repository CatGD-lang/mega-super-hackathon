"""Тесты миграций и хранилища ``PgSyncDeleteStore``.

Живой PostgreSQL по брифу не поднимается: хранилище проверяется на
соединении-фейке, который фиксирует SQL/параметры и отдаёт заготовленные
строки. Так проверяются доверенный скоуп, дедуп, per-bot claim, fencing по
часам PostgreSQL, ограниченное восстановление и атомарный allowlist-журнал.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.db.pg.migrate import MIGRATIONS_DIR
from app.db.pg.sync_outbox import (
    EnqueueError,
    PgSyncDeleteStore,
    SyncAction,
)
from app.db.schema.versions import load_migrations

VERSION = "002_sync_outbox"
ORG = 5
BOT = 11
CHAT = -100
MESSAGE = 77
EVENT = 42
EVENT_TS = 1_700_000_000


# ------------------------------------------------------------- фейк-соединение --


class FakeTransaction:
    """Минимальная транзакция: тест проверяет, что методы её открывают."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> FakeTransaction:
        self.entered += 1
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.exited += 1


class FakeConn:
    """Соединение-фейк: запоминает вызовы, отдаёт заготовки по порядку."""

    def __init__(
        self,
        *,
        fetchrows: tuple[Any, ...] = (),
        fetches: tuple[list[dict[str, Any]], ...] = (),
        fetchvals: tuple[Any, ...] = (1,),
        in_transaction: bool = False,
    ) -> None:
        self._fetchrows = list(fetchrows)
        self._fetches = list(fetches)
        self._fetchvals = list(fetchvals)
        self._in_transaction = in_transaction
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.audits: list[tuple[Any, ...]] = []
        self.transaction_obj = FakeTransaction()

    def transaction(self, *, isolation: str | None = None) -> FakeTransaction:
        self.isolation = isolation
        return self.transaction_obj

    def is_in_transaction(self) -> bool:
        return self._in_transaction

    async def fetchval(self, sql: str, *params: Any) -> Any:
        self.calls.append(("fetchval", sql, params))
        assert self._fetchvals, "неожиданный fetchval"
        return self._fetchvals.pop(0)

    async def fetchrow(self, sql: str, *params: Any) -> Any:
        self.calls.append(("fetchrow", sql, params))
        if not self._fetchrows:
            raise AssertionError("неожиданный fetchrow")
        return self._fetchrows.pop(0)

    async def fetch(self, sql: str, *params: Any) -> list[Any]:
        self.calls.append(("fetch", sql, params))
        if not self._fetches:
            raise AssertionError("неожиданный fetch")
        return self._fetches.pop(0)

    async def execute(self, sql: str, *params: Any) -> str:
        self.calls.append(("execute", sql, params))
        if sql == "SET LOCAL synchronous_commit = on":
            return "SET"
        assert "sync_action_audit" in sql
        self.audits.append(params)
        return "INSERT 0 1"

    def last(self) -> tuple[str, str, tuple[Any, ...]]:
        return self.calls[-1]


def action_row(**overrides: Any) -> dict[str, Any]:
    """Строка ``sync_outbox`` в том виде, в каком её ждёт ``_row``."""
    row: dict[str, Any] = {
        "id": 1,
        "bot_id": BOT,
        "org_id": ORG,
        "chat_id": CHAT,
        "message_id": MESSAGE,
        "event_id": EVENT,
        "event_created_at": EVENT_TS,
        "kind": "delete_message",
        "status": "pending",
        "attempts": 0,
        "next_attempt_at": EVENT_TS,
        "lease_id": None,
        "lease_expires_at": None,
        "last_error_code": None,
        "result": None,
        "created_at": EVENT_TS,
        "updated_at": EVENT_TS,
        "finished_at": None,
    }
    row.update(overrides)
    return row


def event_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "bot_id": BOT,
        "chat_id": CHAT,
        "message_id": MESSAGE,
        "org_id": ORG,
    }
    row.update(overrides)
    return row


async def enqueue(
    conn: FakeConn,
    *,
    org_id: int = ORG,
    event_id: int = EVENT,
    event_ts: int = EVENT_TS,
) -> Any:
    return await PgSyncDeleteStore(conn).enqueue(
        org_id=org_id,
        event_id=event_id,
        event_created_at=event_ts,
        actor_id=9,
        request_id="req-1",
    )


# ---------------------------------------------------------------- миграция --


def test_migration_002_is_registered_and_transactional() -> None:
    registry = load_migrations(MIGRATIONS_DIR)
    assert VERSION in registry.versions
    migration = next(item for item in registry.migrations if item.version == VERSION)
    sql = migration.sql
    code = "\n".join(line.split("--", 1)[0] for line in sql.splitlines()).lower()
    assert "create table if not exists sync_outbox" in code
    assert "create table if not exists sync_action_audit" in code
    assert "idempotency_key   text    not null unique" in code
    assert "where status = 'pending'" in code
    assert "where status = 'running'" in code
    assert "sync_action_audit (org_id, created_at desc)" in code
    for forbidden in ("begin", "commit", "concurrently", "vacuum"):
        assert forbidden not in code


def test_execution_hold_migration_is_registered_after_queue() -> None:
    versions = load_migrations(MIGRATIONS_DIR).versions
    assert versions.index("003_sync_execution_hold") == versions.index(VERSION) + 1


# --------------------------------------------------------------- enqueue --


async def test_enqueue_resolves_scope_from_event_and_locks_chat() -> None:
    conn = FakeConn(
        fetchrows=(event_row(), {"org_id": ORG}, action_row(id=3)),
    )
    result = await enqueue(conn)

    assert result.created is True
    action = result.action
    assert isinstance(action, SyncAction)
    assert (action.bot_id, action.org_id, action.chat_id, action.message_id) == (
        BOT,
        ORG,
        CHAT,
        MESSAGE,
    )
    assert action.public_status == "queued"

    _, event_sql, event_params = conn.calls[0]
    assert "id = $1 AND created_at = $2 AND org_id = $3" in event_sql
    assert event_params == (EVENT, EVENT_TS, ORG)
    _, chat_sql, chat_params = conn.calls[1]
    assert "FOR SHARE" in chat_sql
    assert chat_params == (CHAT,)

    _, insert_sql, insert_params = conn.calls[2]
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in insert_sql
    assert insert_params == (
        BOT,
        ORG,
        CHAT,
        MESSAGE,
        EVENT,
        EVENT_TS,
        f"v1:site-delete:{ORG}:{EVENT_TS}:{EVENT}",
    )
    assert conn.transaction_obj.entered == conn.transaction_obj.exited == 1

    audit = conn.audits[0]
    assert audit[:2] == (3, ORG)
    assert audit[2:6] == (9, EVENT, EVENT_TS, "accepted")
    assert audit[6:11] == (None, "pending", None, 0, "req-1")


@pytest.mark.parametrize(
    ("event", "chat", "code"),
    [
        (None, None, "not_found"),
        (event_row(bot_id=None), None, "bot_unresolved"),
        (event_row(message_id=None), None, "message_missing"),
        (event_row(), {"org_id": ORG + 1}, "chat_moved"),
        (event_row(), None, "chat_moved"),
    ],
)
async def test_enqueue_rejects_untrusted_scope(
    event: dict[str, Any] | None, chat: dict[str, Any] | None, code: str
) -> None:
    fetchrows = (event,) if chat is None and code == "not_found" else (event, chat)
    conn = FakeConn(fetchrows=fetchrows)
    with pytest.raises(EnqueueError) as caught:
        await enqueue(conn)
    assert caught.value.code == code
    assert conn.audits == []
    assert all("sync_action_audit" not in call[1] for call in conn.calls)


async def test_enqueue_deduplicates_without_second_audit() -> None:
    existing = action_row(id=8, status="running", attempts=1)
    conn = FakeConn(fetchrows=(event_row(), {"org_id": ORG}, None, existing))
    result = await enqueue(conn)

    assert result.created is False
    assert result.action.id == 8
    assert result.action.public_status == "running"
    assert conn.audits == []
    _, sql, params = conn.last()
    assert "idempotency_key = $1 AND org_id = $2" in sql
    assert params == (f"v1:site-delete:{ORG}:{EVENT_TS}:{EVENT}", ORG)


# ----------------------------------------------------------------- claim --


async def test_claim_is_per_bot_and_boundedly_dead_letters_expired() -> None:
    expired = {
        "id": 4,
        "org_id": ORG,
        "event_id": EVENT,
        "event_created_at": EVENT_TS,
        "attempts": 5,
    }
    claimed = action_row(id=5, status="running", attempts=3, lease_id="lease-1")
    conn = FakeConn(fetchrows=(), fetches=([expired], [claimed]))
    result = await PgSyncDeleteStore(conn, max_attempts=5, claim_limit=4).claim(bot_id=BOT, limit=2)

    assert [item.id for item in result] == [5]
    assert result[0].lease_id == "lease-1"

    reap_call, claim_call = [call for call in conn.calls if call[0] == "fetch"]
    assert reap_call[0] == "fetch" and claim_call[0] == "fetch"
    assert "attempts >= $2" in reap_call[1] and "LIMIT $3" in reap_call[1]
    assert "OR execution_lease_id IS NOT NULL" in reap_call[1]
    assert reap_call[2] == (BOT, 5, 2)
    assert "bot_id = $1" in claim_call[1]
    assert "execution_lease_id IS NULL" in claim_call[1]
    assert "lease_expires_at <=" in claim_call[1]
    assert "attempts < $2" in claim_call[1]
    assert "FOR UPDATE SKIP LOCKED" in claim_call[1]
    assert claim_call[2] == (BOT, 5, 120, 2)

    audit = conn.audits[0]
    assert audit[0] == 4 and audit[5] == "failed"
    assert audit[6:9] == ("running", "dead", "timeout")
    assert audit[9] == 5


# ------------------------------------------------------------ переходы --


async def test_begin_execution_checks_chat_and_locks_then_rechecks_lease() -> None:
    conn = FakeConn(fetchrows=(action_row(),), fetchvals=(CHAT, 7))
    assert await PgSyncDeleteStore(conn).begin_execution(7, "lease-1") is True
    lease, chat, durable, hold = conn.calls
    assert "execution_lease_id IS NULL" in lease[1] and "FOR UPDATE" in lease[1]
    assert lease[2] == hold[2] == (7, "lease-1")
    assert "UPDATE chats SET org_id = org_id" in chat[1] and chat[2] == (CHAT, ORG)
    assert durable[1] == "SET LOCAL synchronous_commit = on"
    assert "execution_lease_id = lease_id" in hold[1] and "lease_expires_at >" in hold[1]
    assert conn.isolation == "read_committed"
    assert conn.transaction_obj.entered == conn.transaction_obj.exited == 1


async def test_begin_execution_denials() -> None:
    stale = FakeConn(fetchrows=(None,))
    assert not await PgSyncDeleteStore(stale).begin_execution(7, "lease-1")
    assert len(stale.calls) == 1

    moved = FakeConn(fetchrows=(action_row(), action_row(status="dead")), fetchvals=(None,))
    assert not await PgSyncDeleteStore(moved).begin_execution(7, "lease-1")
    assert moved.audits[0][5:9] == ("failed", "running", "dead", "chat_moved")

    expired = FakeConn(fetchrows=(action_row(),), fetchvals=(CHAT, None))
    assert not await PgSyncDeleteStore(expired).begin_execution(7, "lease-1")
    assert expired.audits == []

    nested = FakeConn(in_transaction=True)
    with pytest.raises(ValueError, match="begin_execution"):
        await PgSyncDeleteStore(nested).begin_execution(7, "lease-1")
    assert nested.calls == []


async def test_complete_is_fenced_by_lease_and_pg_clock() -> None:
    conn = FakeConn(fetchrows=(action_row(status="done", attempts=1, result="already_absent"),))
    action = await PgSyncDeleteStore(conn).complete(7, "lease-1", "already_absent")

    assert action is not None and action.status == "done"
    assert "FOR UPDATE" in conn.calls[0][1]
    _, sql, params = conn.calls[1]
    assert "lease_id = $2::uuid AND status = 'running'" in sql
    assert "lease_expires_at > (extract(epoch FROM clock_timestamp()))::bigint" in sql
    assert "execution_lease_id = $2::uuid" in sql
    assert "execution_lease_id = NULL" in sql
    assert params == (7, "lease-1", "already_absent")
    assert conn.audits[0][5:8] == ("succeeded", "running", "done")

    with pytest.raises(ValueError):
        await PgSyncDeleteStore(FakeConn()).complete(7, "lease-1", "maybe")


async def test_lost_lease_writes_nothing() -> None:
    conn = FakeConn(fetchrows=(None,))
    assert await PgSyncDeleteStore(conn).complete(7, "stale", "deleted") is None
    assert conn.audits == []
    assert conn.transaction_obj.exited == 1


async def test_retry_audits_deferred_or_failed_at_limit() -> None:
    conn = FakeConn(fetchrows=(action_row(status="pending", attempts=2),))
    action = await PgSyncDeleteStore(conn, max_attempts=5).retry(7, "lease-1", "network", 30)
    assert action is not None and action.status == "pending"
    _, sql, params = conn.calls[1]
    assert "attempts >= $3 OR (execution_lease_id IS NOT NULL AND NOT $6::boolean)" in sql
    assert params == (7, "lease-1", 5, 30, "network", False)
    assert conn.audits[0][5:9] == ("deferred", "running", "pending", "network")

    dead_conn = FakeConn(fetchrows=(action_row(status="dead", attempts=5),))
    dead = await PgSyncDeleteStore(dead_conn, max_attempts=5).retry(7, "lease-1", "timeout", 30)
    assert dead is not None and dead.status == "dead"
    assert dead_conn.audits[0][5] == "failed"


async def test_fail_and_defer_use_allowlist_codes() -> None:
    conn = FakeConn(fetchrows=(action_row(status="dead", attempts=2),))
    await PgSyncDeleteStore(conn).fail(7, "lease-1", "no_rights")
    assert conn.audits[0][5:9] == ("failed", "running", "dead", "no_rights")

    with pytest.raises(ValueError):
        await PgSyncDeleteStore(FakeConn()).fail(7, "lease-1", "raw Telegram text")

    defer_conn = FakeConn(fetchrows=(action_row(attempts=2),))
    action = await PgSyncDeleteStore(defer_conn).defer(7, "lease-1", 15)
    assert action is not None and action.status == "pending"
    _, sql, params = defer_conn.calls[1]
    assert "GREATEST(attempts - 1, 0)" in sql
    assert "execution_lease_id IS NULL" in sql
    assert params == (7, "lease-1", 15)
    assert defer_conn.audits[0][5:9] == (
        "deferred",
        "running",
        "pending",
        "rate_limited",
    )


async def test_release_hold_requires_confirmed_rejection() -> None:
    store = PgSyncDeleteStore(FakeConn())
    for reason in ("timeout", "network", "internal", "unconfirmed", "chat_moved"):
        with pytest.raises(ValueError, match="release_hold"):
            await store.retry(7, "lease-1", reason, 30, release_hold=True)
        with pytest.raises(ValueError, match="release_hold"):
            await store.fail(7, "lease-1", reason, release_hold=True)

    conn = FakeConn(fetchrows=(action_row(status="dead"),))
    assert await PgSyncDeleteStore(conn).fail(7, "lease-1", "rejected", release_hold=True)
    assert conn.calls[1][2] == (7, "lease-1", "rejected", True)
    assert conn.audits[0][5:9] == ("failed", "running", "dead", "rejected")


# ------------------------------------------------------- чтение и requeue --


async def test_get_list_and_requeue_are_org_scoped() -> None:
    conn = FakeConn(fetchrows=(action_row(id=7),))
    action = await PgSyncDeleteStore(conn).get(ORG, 7)
    assert action is not None and action.id == 7
    assert conn.last()[1].endswith("WHERE id = $1 AND org_id = $2")
    assert conn.last()[2] == (7, ORG)

    list_conn = FakeConn(fetches=([action_row(id=6)],))
    rows = await PgSyncDeleteStore(list_conn).list_for_org(ORG, cursor=7, limit=10)
    assert [row.id for row in rows] == [6]
    assert "org_id = $1" in list_conn.last()[1]
    assert list_conn.last()[2] == (ORG, 7, 10)

    requeue_conn = FakeConn(fetchrows=(action_row(status="pending", attempts=0),))
    requeued = await PgSyncDeleteStore(requeue_conn).requeue_failed(
        ORG, 7, actor_id=9, request_id="req-2"
    )
    assert requeued is not None and requeued.status == "pending"
    _, sql, params = requeue_conn.calls[0]
    assert "id = $1 AND org_id = $2 AND status = 'dead'" in sql
    assert "execution_lease_id IS NULL" in sql
    assert params == (7, ORG)
    assert requeue_conn.audits[0][5:9] == ("requeued", "dead", "pending", None)
