"""Устойчивость авто-удаления: миграция, репозиторий, добор после рестарта."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app.bot import build_app
from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.repositories import PendingDelete, PendingDeleteRepository
from app.services.actions import ActionKind, ModerationAction
from app.services.telegram_executor import TelegramActionExecutor
from app.utils.settings import Settings

CHAT_ID = -1001
NOW = 10_000
# Все миграции после 001: тест не привязан к их числу, новые файлы подхватываются сами.
LATER_MIGRATIONS = [path.stem for path in sorted(MIGRATIONS_DIR.glob("*.sql"))][1:]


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

        assert await init_db(conn) == LATER_MIGRATIONS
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


# --- Обратная совместимость, перезапуск и ошибки удаления ---

TABLES_001 = ("chats", "chat_filters", "whitelist", "warnings", "events", "settings")
FAKE_TOKEN = "123456789:" + "A" * 35


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FlakyBot(FakeBot):
    """Удаление заданных сообщений падает так же, как в Telegram."""

    def __init__(self, errors: dict[int, Exception]) -> None:
        super().__init__()
        self.errors = errors

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        await super().delete_message(chat_id, message_id)
        if message_id in self.errors:
            raise self.errors[message_id]


class AppBot(FakeBot):
    """Подмена Bot для build_app: без сети, с закрываемой сессией."""

    def __init__(self) -> None:
        super().__init__()
        self.session_closed = False
        self.session = SimpleNamespace(close=self._close_session)

    async def _close_session(self) -> None:
        self.session_closed = True


class UnreadableStore(PendingDeleteRepository):
    async def list_all(self) -> list[PendingDelete]:
        raise sqlite3.OperationalError("database is locked")


def api_error(kind: type[TelegramBadRequest | TelegramForbiddenError], text: str) -> Exception:
    return kind(method=SimpleNamespace(), message=text)  # type: ignore[arg-type]


async def dump(
    conn: aiosqlite.Connection, table: str, columns: tuple[str, ...] | None = None
) -> list[tuple]:
    cols = ", ".join(columns) if columns else "*"
    async with conn.execute(f"SELECT {cols} FROM {table} ORDER BY rowid") as cur:
        return [tuple(row) for row in await cur.fetchall()]


async def columns_of(conn: aiosqlite.Connection, table: str) -> tuple[str, ...]:
    async with conn.execute(f"PRAGMA table_info({table})") as cur:
        return tuple(row["name"] for row in await cur.fetchall())


async def first_done(executor: TelegramActionExecutor) -> None:
    """Дождаться первой завершённой задачи удаления, остальные не трогать."""
    done, _ = await asyncio.wait(
        tuple(executor._tasks), timeout=5, return_when=asyncio.FIRST_COMPLETED
    )
    assert len(done) == 1


async def test_db_with_only_001_and_data_migrates_without_loss(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    only_first = tmp_path / "m1"
    only_first.mkdir()
    (only_first / "001_init.sql").write_text(
        (MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8"), encoding="utf-8"
    )

    # Версия бота до 002: схема только из 001 и данные во всех её таблицах.
    conn = await connect(path)
    try:
        assert await init_db(conn, only_first) == ["001_init"]
        await conn.executescript(
            """
            INSERT INTO chats(chat_id, title, mode, created_at, updated_at)
                VALUES (-1001, 'Группа', 'auto', 1, 2);
            INSERT INTO chat_filters(chat_id, detector, weight, options_json)
                VALUES (-1001, 'keywords', 1.5, '{"a": 1}');
            INSERT INTO whitelist(chat_id, user_id, added_by, reason, created_at)
                VALUES (-1001, 42, 7, 'свой', 3);
            INSERT INTO warnings(chat_id, user_id, rule_id, reason, created_at, expires_at)
                VALUES (-1001, 42, 'spam_bulk', 'спам', 4, 1000);
            INSERT INTO events(chat_id, message_id, user_id, verdict, score, findings_json,
                               action, rule_id, created_at)
                VALUES (-1001, 10, 42, 'block', 85, '[]', 'delete', 'recr_invite_link', 5);
            INSERT INTO settings(key, value, updated_at) VALUES ('timezone', 'UTC', 6);
            """
        )
        before = {table: await dump(conn, table) for table in TABLES_001}
        # Поздние миграции добавляют колонки (например, в chats): сравниваем 001-колонки.
        old_columns = {table: await columns_of(conn, table) for table in TABLES_001}
        old_versions = await dump(conn, "schema_migrations")
    finally:
        await conn.close()
    assert all(before.values())

    # Первый старт новой версии: применяются все миграции после 001, данные на месте.
    conn = await connect(path)
    try:
        assert await init_db(conn) == LATER_MIGRATIONS
        assert {
            table: await dump(conn, table, old_columns[table]) for table in TABLES_001
        } == before
        versions = await dump(conn, "schema_migrations")
        assert versions[0] == old_versions[0]
        assert [row[0] for row in versions] == ["001_init", *LATER_MIGRATIONS]
        async with conn.execute("PRAGMA integrity_check") as cur:
            assert (await cur.fetchone())[0] == "ok"
        async with conn.execute("PRAGMA foreign_key_check") as cur:
            assert await cur.fetchall() == []
        await PendingDeleteRepository(conn).add(CHAT_ID, 1, 100, now=1)
    finally:
        await conn.close()

    # Второй старт: миграции не повторяются, новая таблица не очищается.
    conn = await connect(path)
    try:
        assert await init_db(conn) == []
        assert {
            table: await dump(conn, table, old_columns[table]) for table in TABLES_001
        } == before
        assert await PendingDeleteRepository(conn).list_all() == [PendingDelete(CHAT_ID, 1, 100)]
    finally:
        await conn.close()


async def test_restart_deletes_overdue_and_reschedules_future(tmp_path: Path) -> None:
    path = tmp_path / "restart.db"
    clock = Clock(NOW)

    # Первый процесс: два уведомления с разницей 50 с, TTL 60 с, затем остановка.
    conn = await connect(path)
    try:
        await init_db(conn)
        bot = FakeBot()
        store = PendingDeleteRepository(conn)
        executor = TelegramActionExecutor(
            bot,  # type: ignore[arg-type]
            notice_ttl=60,
            clock=clock,
            sleep=FakeSleep(),
            store=store,
        )
        await executor.execute(notify())  # 701, удалить в NOW + 60
        clock.now = NOW + 50
        await executor.execute(notify())  # 702, удалить в NOW + 110
        await executor.close()
        assert bot.calls == []
        assert [(p.message_id, p.delete_at) for p in await store.list_all()] == [
            (701, NOW + 60),
            (702, NOW + 110),
        ]
    finally:
        await conn.close()

    # Новый процесс через 80 с: новые соединение, хранилище, исполнитель и Bot.
    conn = await connect(path)
    try:
        await init_db(conn)
        bot2 = FakeBot()
        sleep2 = FakeSleep()
        store2 = PendingDeleteRepository(conn)
        executor2 = TelegramActionExecutor(
            bot2,  # type: ignore[arg-type]
            notice_ttl=60,
            clock=lambda: NOW + 80,
            sleep=sleep2,
            store=store2,
        )
        await executor2.start()
        await first_done(executor2)

        # Просроченное удалено сразу, будущее ждёт остаток срока.
        assert bot2.calls == [("delete", CHAT_ID, 701)]
        assert sleep2.delays == [30]
        assert await store2.list_all() == [PendingDelete(CHAT_ID, 702, NOW + 110)]

        sleep2.gate.set()
        await drain(executor2)
        assert bot2.calls == [("delete", CHAT_ID, 701), ("delete", CHAT_ID, 702)]
        assert await store2.list_all() == []
    finally:
        await conn.close()


async def test_start_survives_delete_errors_and_clears_records(db: aiosqlite.Connection) -> None:
    store = PendingDeleteRepository(db)
    for message_id in (1, 2, 3, 4):
        await store.add(CHAT_ID, message_id, NOW - 10, now=NOW - 70)
    bot = FlakyBot(
        {
            1: api_error(TelegramBadRequest, "Bad Request: message to delete not found"),
            2: api_error(TelegramForbiddenError, "Forbidden: bot was kicked from the chat"),
            3: RuntimeError("boom"),
        }
    )
    executor = TelegramActionExecutor(
        bot,  # type: ignore[arg-type]
        clock=lambda: NOW,
        sleep=FakeSleep(),
        store=store,
    )

    await executor.start()  # ошибки удаления не выходят из старта
    results = await asyncio.gather(*tuple(executor._tasks), return_exceptions=True)

    assert results == [None, None, None, None]
    assert sorted(call[2] for call in bot.calls) == [1, 2, 3, 4]  # сбой не мешает остальным
    assert await store.list_all() == []  # ни одна запись не зависла

    # Следующий перезапуск ничего не повторяет.
    again = FakeBot()
    executor_next = TelegramActionExecutor(
        again,  # type: ignore[arg-type]
        clock=lambda: NOW + 60,
        sleep=FakeSleep(),
        store=store,
    )
    await executor_next.start()
    assert not executor_next._tasks
    assert again.calls == []


async def test_start_survives_unreadable_store(db: aiosqlite.Connection) -> None:
    bot = FakeBot()
    executor = TelegramActionExecutor(bot, store=UnreadableStore(db))  # type: ignore[arg-type]

    await executor.start()

    assert not executor._tasks
    assert bot.calls == []


async def test_build_app_restores_pending_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "app.db"
    now = int(time.time())
    conn = await connect(path)
    try:
        await init_db(conn)
        store = PendingDeleteRepository(conn)
        await store.add(CHAT_ID, 11, now - 5, now=now - 65)  # срок прошёл во время простоя
        await store.add(CHAT_ID, 12, now + 3600, now=now)  # срок ещё не наступил
    finally:
        await conn.close()

    bot = AppBot()
    monkeypatch.delenv("CLASSIFIER_URL", raising=False)
    monkeypatch.setattr("app.bot.create_bot", lambda settings: bot)
    settings = Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=(), database_path=path)

    app = await build_app(settings)
    try:
        assert app.executor is not None
        await first_done(app.executor)
        assert bot.calls == [("delete", CHAT_ID, 11)]
        remaining = await PendingDeleteRepository(app.conn).list_all()
        assert [p.message_id for p in remaining] == [12]
    finally:
        await app.close()
    assert bot.session_closed

    # Остановка не теряет будущее удаление: оно ждёт следующего старта.
    conn = await connect(path)
    try:
        assert [p.message_id for p in await PendingDeleteRepository(conn).list_all()] == [12]
    finally:
        await conn.close()
