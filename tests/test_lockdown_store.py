"""Тесты нейтрального порта ``LockdownStore`` и его SQLite/PG реализаций.

Проверяем контракт хранения режимов чата: ``put``/``get``/``remove``/
``add_kicked``/``due``, сохранение прав при повторном включении, границу
``until <= now``. PG-паритет — отдельным тестом, который скипается без
``SHIELD_PG_DSN`` (живой Postgres в прогоне не поднимается).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiosqlite
import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.methods import SetChatPermissions
from aiogram.types import Chat, Message, Update, User
from asyncpg import PostgresError

from app.commands import Access
from app.db.pg.moderation import PgStore
from app.handlers.lockdown import cmd_kickall, on_startup
from app.middlewares.context import ContextMiddleware
from app.services.lockdown import (
    DEFAULT_PERMISSIONS,
    LOCKED_PERMISSIONS,
    RAID,
    RO,
    Lockdown,
    LockdownRepository,
    LockdownService,
    LockdownStore,
    SqliteLockdownStore,
    format_until,
)
from app.texts import lockdown as texts
from app.utils.settings import Settings
from tests.pg_support import PG_DSN
from tests.pg_support import available as pg_available

requires_pg = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

CHAT = -1001
CHAT2 = -1002

#: DDL как в ``migrations/007_lockdown.sql`` (поля и PK совпадают).
_DDL = """
CREATE TABLE IF NOT EXISTS lockdowns (
    chat_id          INTEGER NOT NULL,
    kind             TEXT    NOT NULL CHECK (kind IN ('ro', 'raid')),
    until            INTEGER,
    permissions_json TEXT,
    kicked           INTEGER NOT NULL DEFAULT 0,
    created_by       INTEGER,
    created_at       INTEGER NOT NULL,
    PRIMARY KEY (chat_id, kind)
)
"""


@pytest_asyncio.fixture
async def sqlite_store() -> AsyncIterator[SqliteLockdownStore]:
    """Свежая SQLite-таблица ``lockdowns`` под каждый тест."""
    conn = await aiosqlite.connect(":memory:")
    await conn.execute(_DDL)
    await conn.commit()
    try:
        yield SqliteLockdownStore(conn)
    finally:
        await conn.close()


# --- SQLite-контракт ---------------------------------------------------------


async def test_put_get_roundtrip(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(
        CHAT, RO, until=100, now=10, permissions_json='{"can_send_messages": true}', created_by=7
    )

    state = await sqlite_store.get(CHAT, RO)

    assert state == Lockdown(CHAT, RO, 100, '{"can_send_messages": true}', 0, 7, 10)
    assert await sqlite_store.get(CHAT, RAID) is None


async def test_repeat_put_updates_only_until(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(
        CHAT, RO, until=100, now=10, permissions_json='{"a": true}', created_by=7
    )
    # Повторное включение: новый срок, но права/автор/создание не трогаем.
    await sqlite_store.put(
        CHAT, RO, until=200, now=20, permissions_json='{"a": false}', created_by=9
    )

    state = await sqlite_store.get(CHAT, RO)

    assert state is not None
    assert state.until == 200
    assert state.permissions_json == '{"a": true}'
    assert state.created_by == 7
    assert state.created_at == 10


async def test_remove_reports_whether_row_existed(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(CHAT, RAID, until=100, now=10)

    assert await sqlite_store.remove(CHAT, RAID) is True
    assert await sqlite_store.remove(CHAT, RAID) is False
    assert await sqlite_store.get(CHAT, RAID) is None


async def test_add_kicked_counts_only_raid(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(CHAT, RAID, until=100, now=10)
    await sqlite_store.put(CHAT, RO, until=100, now=10)

    assert await sqlite_store.add_kicked(CHAT) == 1
    assert await sqlite_store.add_kicked(CHAT) == 2
    # Нет raid-строки — счётчик остаётся 0, ro не затрагивается.
    assert await sqlite_store.add_kicked(CHAT2) == 0
    ro = await sqlite_store.get(CHAT, RO)
    assert ro is not None and ro.kicked == 0


async def test_due_includes_until_boundary_and_skips_null(
    sqlite_store: SqliteLockdownStore,
) -> None:
    await sqlite_store.put(CHAT, RAID, until=80, now=10)  # попадёт в due(100)
    await sqlite_store.put(CHAT, RO, until=200, now=10)  # позже due(100)
    await sqlite_store.put(CHAT2, RO, until=None, now=10)  # бессрочный — не due

    assert [(s.chat_id, s.kind) for s in await sqlite_store.due(100)] == [(CHAT, RAID)]
    # Граница включительна: until == now снимается.
    at_boundary = {(s.chat_id, s.kind) for s in await sqlite_store.due(200)}
    assert at_boundary == {(CHAT, RAID), (CHAT, RO)}
    # Бессрочный режим (until IS NULL) в due не попадает никогда.
    assert (CHAT2, RO) not in {(s.chat_id, s.kind) for s in await sqlite_store.due(10**9)}


def test_sqlite_store_satisfies_port() -> None:
    # ``LockdownRepository`` — прежнее имя той же SQLite-реализации.
    assert LockdownRepository is SqliteLockdownStore
    assert issubclass(SqliteLockdownStore, LockdownStore)


async def test_service_accepts_conn_and_store(sqlite_store: SqliteLockdownStore) -> None:
    conn = sqlite_store.conn
    by_conn = LockdownService(object(), conn)
    assert isinstance(by_conn.repo, SqliteLockdownStore)
    assert by_conn.events is not None  # журнал строится из соединения

    by_store = LockdownService(object(), sqlite_store)
    assert by_store.repo is sqlite_store
    assert by_store.events is None  # в этом вызове передан только порт состояния


class _StaleDueStore:
    """``due`` отдаёт устаревший снимок, ``get`` — уже продлённую строку."""

    def __init__(self, snapshot: Lockdown, fresh: Lockdown) -> None:
        self._snapshot = snapshot
        self._fresh = fresh
        self.get_calls = 0

    async def get(self, chat_id: int, kind: str) -> Lockdown | None:
        self.get_calls += 1
        return self._fresh

    async def put(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover - не вызывается
        raise AssertionError("put не должен вызываться при истечении")

    async def remove(self, chat_id: int, kind: str) -> bool:  # pragma: no cover
        return False

    async def add_kicked(self, chat_id: int) -> int:  # pragma: no cover
        return 0

    async def due(self, now: int) -> list[Lockdown]:
        return [self._snapshot]


async def test_expire_due_skips_lockdown_extended_concurrently() -> None:
    """Пока обрабатывали снимок, режим продлили — истечение не должно его снять."""
    snapshot = Lockdown(
        CHAT, RO, until=50, permissions_json=None, kicked=0, created_by=None, created_at=10
    )
    fresh = Lockdown(
        CHAT, RO, until=10_000, permissions_json=None, kicked=0, created_by=None, created_at=10
    )
    store = _StaleDueStore(snapshot, fresh)
    service = LockdownService(SimpleNamespace(), store, clock=lambda: 100)

    assert await service.expire_due() == []
    assert store.get_calls == 1


async def test_due_delete_guards_snapshot_and_returns_latest_kicks(
    sqlite_store: SqliteLockdownStore,
) -> None:
    await sqlite_store.put(CHAT, RAID, until=50, now=10)
    (old,) = await sqlite_store.due(50)
    assert await sqlite_store.extend(CHAT, RAID, 60)
    assert await sqlite_store.remove_due(old, 100) is None
    (renewed,) = await sqlite_store.due(60)
    assert await sqlite_store.remove_due(renewed, 59) is None
    await sqlite_store.remove(CHAT, RAID)
    assert not await sqlite_store.extend(CHAT, RAID, 70)
    await sqlite_store.put(CHAT, RAID, until=60, now=20)
    assert await sqlite_store.remove_due(renewed, 60) is None
    (latest,) = await sqlite_store.due(60)
    assert await sqlite_store.add_kicked(CHAT) == 1
    removed = await sqlite_store.remove_due(latest, 60)
    assert removed is not None and removed.kicked == 1
    assert await sqlite_store.remove_due(latest, 60) is None


@pytest.mark.parametrize("via_join", [False, True])
async def test_raid_expiry_loses_to_renewal_at_delete(
    sqlite_store: SqliteLockdownStore, monkeypatch: pytest.MonkeyPatch, via_join: bool
) -> None:
    await sqlite_store.put(CHAT, RAID, until=50, now=10)
    delete = sqlite_store.remove_due

    async def renew_then_delete(state: Lockdown, now: int) -> Lockdown | None:
        assert await sqlite_store.extend(CHAT, RAID, 200)
        return await delete(state, now)

    monkeypatch.setattr(sqlite_store, "remove_due", renew_then_delete)
    events = SimpleNamespace(add=AsyncMock())
    bot = SimpleNamespace(
        get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
        ban_chat_member=AsyncMock(),
        unban_chat_member=AsyncMock(),
    )
    service = LockdownService(bot, sqlite_store, clock=lambda: 100, events=events)
    if via_join:
        result = await service.on_join(CHAT, SimpleNamespace(id=1))
        assert result.kicked and result.expired_text is None
        assert events.add.await_args.kwargs["action"] == "lockdown:raidkick"
    else:
        assert await service.expire_due() == []
        events.add.assert_not_awaited()
    state = await sqlite_store.get(CHAT, RAID)
    assert state is not None and state.until == 200


async def test_ro_renewal_waits_for_inflight_telegram_in_same_loop(
    sqlite_store: SqliteLockdownStore,
) -> None:
    await sqlite_store.put(CHAT, RO, until=50, now=10)
    restoring = asyncio.Event()
    restored = asyncio.Event()
    renewal_started = asyncio.Event()
    calls = []

    async def set_permissions(chat_id: int, permissions: Any, **kwargs: Any) -> None:
        calls.append(permissions)
        if permissions == DEFAULT_PERMISSIONS:
            restoring.set()
            await restored.wait()

    bot = SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(permissions=DEFAULT_PERMISSIONS)),
        set_chat_permissions=set_permissions,
    )
    expiry = LockdownService(bot, sqlite_store, clock=lambda: 100)
    renewal = LockdownService(bot, SqliteLockdownStore(sqlite_store.conn), clock=lambda: 100)

    async def renew() -> str:
        await restoring.wait()
        renewal_started.set()
        return await renewal.close_chat(CHAT, moderator_id=7, duration=100)

    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        expiry_task = group.create_task(expiry.expire_due())
        renew_task = group.create_task(renew())
        await renewal_started.wait()
        before = await sqlite_store.get(CHAT, RO)
        assert before is not None and before.until == 50
        restored.set()
    assert expiry_task.result() == [(CHAT, texts.RO_EXPIRED)]
    assert renew_task.result() == texts.RO_ON_UNTIL.format(until=format_until(200))
    assert calls == [DEFAULT_PERMISSIONS, LOCKED_PERMISSIONS]
    after = await sqlite_store.get(CHAT, RO)
    assert after is not None and after.until == 200


async def test_ro_cross_process_renewal_during_telegram_preserves_row(
    sqlite_store: SqliteLockdownStore,
) -> None:
    await sqlite_store.put(CHAT, RO, until=50, now=10)

    async def restore(*args: Any, **kwargs: Any) -> None:
        # Прямой вызов порта моделирует другой процесс, не владеющий локальным lock.
        assert await sqlite_store.extend(CHAT, RO, 200)

    bot = SimpleNamespace(set_chat_permissions=AsyncMock(side_effect=restore))
    events = SimpleNamespace(add=AsyncMock())
    service = LockdownService(bot, sqlite_store, clock=lambda: 100, events=events)
    assert await service.expire_due() == []
    bot.set_chat_permissions.assert_awaited_once()
    events.add.assert_not_awaited()
    state = await sqlite_store.get(CHAT, RO)
    assert state is not None and state.until == 200


async def test_ro_telegram_failure_preserves_due_row(sqlite_store: SqliteLockdownStore) -> None:
    await sqlite_store.put(CHAT, RO, until=50, now=10)
    err = TelegramBadRequest(
        method=SetChatPermissions(chat_id=CHAT, permissions=DEFAULT_PERMISSIONS), message="ошибка"
    )
    bot = SimpleNamespace(set_chat_permissions=AsyncMock(side_effect=err))
    events = SimpleNamespace(add=AsyncMock())
    service = LockdownService(bot, sqlite_store, clock=lambda: 100, events=events)
    assert await service.expire_due() == [(CHAT, texts.RO_FAILED.format(error="ошибка"))]
    assert await sqlite_store.due(100)
    events.add.assert_not_awaited()


@pytest.mark.parametrize("journal_fails", [False, True])
async def test_pg_command_without_db_uses_pg_event_facet(
    journal_fails: bool, caplog: pytest.LogCaptureFixture
) -> None:
    conn = SimpleNamespace(
        fetchrow=AsyncMock(
            side_effect=[None, PostgresError() if journal_fails else {"id": 1, "org_id": None}, {}]
        ),
        execute=AsyncMock(),
        transaction=nullcontext,
    )
    repos = PgStore(conn)
    token = "123456789:" + "A" * 35
    dispatcher = Dispatcher(access=Access.ADMIN)
    dispatcher.update.outer_middleware(
        ContextMiddleware(store=repos, settings=Settings(bot_token=token, allowed_chat_ids=()))
    )
    router = Router()
    router.message.register(cmd_kickall, Command("kickall"))
    dispatcher.include_router(router)
    bot = Bot(token)
    bot.send_message = AsyncMock()
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=CHAT, type="supergroup"),
        from_user=User(id=7, is_bot=False, first_name="Модератор"),
        text="/kickall",
    )
    try:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))
    finally:
        await bot.session.close()

    sql, *params = conn.execute.await_args.args
    assert "INSERT INTO lockdowns" in sql and params[1] == RAID
    sql, *params = conn.fetchrow.await_args_list[1].args
    assert "INSERT INTO events" in sql
    assert params[2] == 7 and params[6] == "lockdown:raid"
    assert json.loads(params[5])[0]["category"] == "LOCKDOWN"
    if not journal_fails:
        assert "INSERT INTO chat_counters" in conn.fetchrow.await_args_list[2].args[0]
    bot.send_message.assert_awaited_once()
    assert ("не удалось записать событие" in caplog.text) is journal_fails


async def test_pg_startup_finds_context_store() -> None:
    row = dict(zip(Lockdown.__dataclass_fields__, (CHAT, RAID, 50, None, 2, 7, 10), strict=True))
    conn = SimpleNamespace(
        fetch=AsyncMock(return_value=[row]),
        fetchrow=AsyncMock(side_effect=[row, {"id": 1, "org_id": None}, {}]),
        transaction=nullcontext,
    )
    dispatcher = SimpleNamespace(
        update=SimpleNamespace(outer_middleware=[SimpleNamespace(store=PgStore(conn))])
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    await on_startup(bot, dispatcher)
    sql, *params = conn.fetchrow.await_args_list[0].args
    assert "AND created_at = $3 AND until = $4 AND until <= $5" in sql
    assert params[:4] == [CHAT, RAID, 10, 50]
    assert conn.fetchrow.await_args_list[1].args[7] == "lockdown:raidoff"
    assert "INSERT INTO chat_counters" in conn.fetchrow.await_args_list[2].args[0]
    bot.send_message.assert_awaited_once_with(
        CHAT, texts.RAID_EXPIRED.format(kicked=2), disable_notification=True
    )


# --- PG-паритет (скип без DSN) ----------------------------------------------


def _norm(state: Lockdown | None) -> tuple[Any, ...] | None:
    """Нормализуем DTO для сравнения: JSONB-текст парсим (формат разный)."""
    if state is None:
        return None
    perms = None if state.permissions_json is None else json.loads(state.permissions_json)
    return (
        state.chat_id,
        state.kind,
        state.until,
        perms,
        state.kicked,
        state.created_by,
        state.created_at,
    )


async def _run_scenario(store: LockdownStore) -> dict[str, Any]:
    """Одинаковый сценарий на любом бэкенде; возвращает нормализованный отчёт."""
    await store.put(CHAT, RO, until=100, now=10, permissions_json='{"a": true}', created_by=7)
    first = _norm(await store.get(CHAT, RO))
    # Повтор: меняется только срок, права/автор/created_at сохраняются.
    await store.put(CHAT, RO, until=200, now=20, permissions_json='{"a": false}', created_by=9)
    second = _norm(await store.get(CHAT, RO))

    await store.put(CHAT, RAID, until=80, now=10, created_by=7)
    kicked = [await store.add_kicked(CHAT), await store.add_kicked(CHAT)]

    await store.put(CHAT2, RO, until=None, now=10)  # бессрочный
    due100 = sorted((s.chat_id, s.kind) for s in await store.due(100))
    due200 = sorted((s.chat_id, s.kind) for s in await store.due(200))
    [snapshot] = await store.due(100)
    extended = await store.extend(CHAT, RAID, 250)
    stale = _norm(await store.remove_due(snapshot, 250))
    latest = await store.get(CHAT, RAID)
    assert latest is not None
    expired = _norm(await store.remove_due(latest, 250))

    removed1 = await store.remove(CHAT, RO)
    removed2 = await store.remove(CHAT, RO)
    gone = _norm(await store.get(CHAT, RO))
    return {
        "first": first,
        "second": second,
        "kicked": kicked,
        "due100": due100,
        "due200": due200,
        "extended": extended,
        "stale": stale,
        "expired": expired,
        "removed": [removed1, removed2],
        "gone": gone,
    }


@requires_pg
async def test_pg_matches_sqlite(sqlite_store: SqliteLockdownStore) -> None:
    from app.db.pg.lockdown import PgLockdownStore
    from tests.pg_support import driver_kind as pg_driver_kind

    if pg_driver_kind() != "asyncpg":
        pytest.skip("PgLockdownStore работает только с asyncpg")

    import asyncpg

    conn = await asyncpg.connect(PG_DSN)
    try:
        # Временная таблица скрывает публичную; никакого удаления рабочих строк.
        await conn.execute("CREATE TEMP TABLE lockdowns (LIKE public.lockdowns INCLUDING ALL)")
        pg_store = PgLockdownStore(conn)
        assert await _run_scenario(pg_store) == await _run_scenario(sqlite_store)
    finally:
        await conn.close()
