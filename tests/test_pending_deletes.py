"""Устойчивость авто-удаления: миграция, репозиторий, добор после рестарта."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import aiosqlite

from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.repositories import PendingDeleteRepository
from app.services.actions import ActionKind, ModerationAction
from app.services.telegram_executor import TelegramActionExecutor

CHAT_ID = -1001
NOW = 10_000


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.next_id = 700

    async def send_message(self, chat_id: int, text: str, **kwargs: object) -> object:
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.calls.append(("delete", chat_id, message_id))


class FakeSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []
        self.gate = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        await self.gate.wait()


def make(
    db: aiosqlite.Connection, bot: FakeBot | None = None
) -> tuple[TelegramActionExecutor, FakeBot, FakeSleep, PendingDeleteRepository]:
    bot = bot or FakeBot()
    sleep = FakeSleep()
    store = PendingDeleteRepository(db)
    executor = TelegramActionExecutor(
        bot,  # type: ignore[arg-type]
        notice_ttl=60,
        clock=lambda: NOW,
        sleep=sleep,
        store=store,
    )
    return executor, bot, sleep, store


async def drain(executor: TelegramActionExecutor) -> None:
    await asyncio.gather(*tuple(executor._tasks))


def notify() -> ModerationAction:
    return ModerationAction(kind=ActionKind.NOTIFY_ADMINS, chat_id=CHAT_ID, text="привет")


async def test_migration_002_is_idempotent_and_backward_compatible(tmp_path: Path) -> None:
    conn = await connect(tmp_path / "old.db")
    try:
        # «Старая» БД: применена только 001, в ней уже есть данные.
        only_first = tmp_path / "m"
        only_first.mkdir()
        (only_first / "001_init.sql").write_text(
            (MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8"), encoding="utf-8"
        )
        assert await init_db(conn, only_first) == ["001_init"]
        await conn.execute("INSERT INTO settings(key, value, updated_at) VALUES ('k', 'v', 1)")
        await conn.commit()

        assert await init_db(conn) == ["002_pending_deletes"]
        assert await init_db(conn) == []
        # Повторный прогон самого SQL тоже безопасен.
        sql = (MIGRATIONS_DIR / "002_pending_deletes.sql").read_text(encoding="utf-8")
        await conn.executescript(sql)

        async with conn.execute("SELECT value FROM settings WHERE key = 'k'") as cur:
            assert (await cur.fetchone())["value"] == "v"
        async with conn.execute("PRAGMA index_list(pending_deletes)") as cur:
            names = {row["name"] for row in await cur.fetchall()}
        assert "idx_pending_deletes_delete_at" in names
    finally:
        await conn.close()


async def test_repository_add_remove_due(db: aiosqlite.Connection) -> None:
    store = PendingDeleteRepository(db)
    await store.add(CHAT_ID, 1, 100, now=1)
    await store.add(CHAT_ID, 2, 300, now=1)
    await store.add(CHAT_ID, 1, 200, now=1)  # повтор обновляет срок

    assert [(p.message_id, p.delete_at) for p in await store.list_all()] == [(1, 200), (2, 300)]
    assert [p.message_id for p in await store.list_due(now=250)] == [1]
    assert await store.remove(CHAT_ID, 1) is True
    assert await store.remove(CHAT_ID, 1) is False


async def test_notice_is_persisted_and_cleared_after_delete(db: aiosqlite.Connection) -> None:
    executor, bot, sleep, store = make(db)
    await executor.execute(notify())

    pending = await store.list_all()
    assert [(p.chat_id, p.message_id, p.delete_at) for p in pending] == [(CHAT_ID, 701, NOW + 60)]

    sleep.gate.set()
    await drain(executor)
    assert ("delete", CHAT_ID, 701) in bot.calls
    assert await store.list_all() == []


async def test_close_keeps_record_and_restart_deletes_overdue(tmp_path: Path) -> None:
    path = tmp_path / "restart.db"

    conn = await connect(path)
    await init_db(conn)
    executor, bot, sleep, store = make(conn)
    await executor.execute(notify())
    await asyncio.sleep(0)
    await executor.close()  # «остановка»: удалений не было, запись осталась
    assert bot.calls == []
    assert len(await store.list_all()) == 1
    await conn.close()

    # «Перезапуск» спустя время: срок давно прошёл.
    conn = await connect(path)
    try:
        await init_db(conn)
        bot2 = FakeBot()
        store2 = PendingDeleteRepository(conn)
        executor2 = TelegramActionExecutor(
            bot2,  # type: ignore[arg-type]
            clock=lambda: NOW + 3600,
            sleep=FakeSleep(),
            store=store2,
        )
        await executor2.start()
        await drain(executor2)

        assert bot2.calls == [("delete", CHAT_ID, 701)]
        assert await store2.list_all() == []
    finally:
        await conn.close()


async def test_start_reschedules_future_with_remaining_delay(db: aiosqlite.Connection) -> None:
    executor, bot, sleep, store = make(db)
    await store.add(CHAT_ID, 5, NOW + 25, now=NOW)
    await store.add(CHAT_ID, 6, NOW - 5, now=NOW)

    await executor.start()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert sleep.delays == [25]  # будущее ждёт остаток, просроченное — сразу
    assert ("delete", CHAT_ID, 6) in bot.calls
    assert ("delete", CHAT_ID, 5) not in bot.calls

    sleep.gate.set()
    await drain(executor)
    assert ("delete", CHAT_ID, 5) in bot.calls
    assert await store.list_all() == []


async def test_start_without_store_is_noop() -> None:
    executor = TelegramActionExecutor(FakeBot())  # type: ignore[arg-type]
    await executor.start()
    assert not executor._tasks
