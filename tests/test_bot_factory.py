"""Сборка приложения без запуска polling и без сети."""

from __future__ import annotations

import asyncio

import aiosqlite
import pytest
from aiogram import Bot, Dispatcher

import app.bot as bot_module
from app.bot import App, build_app, create_bot, create_dispatcher
from app.db.database import MIGRATIONS_DIR
from app.utils.settings import ConfigError, Settings

FAKE_TOKEN = "123456789:" + "A" * 35
ROUTERS = {"commands", "admin", "membership", "members", "moderation"}


def make_settings(database_path=None) -> Settings:
    settings = Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=())
    if database_path is not None:
        settings = Settings(
            bot_token=FAKE_TOKEN,
            allowed_chat_ids=(),
            database_path=database_path,
        )
    return settings


async def test_factories_create_objects_without_network(db: aiosqlite.Connection) -> None:
    settings = make_settings()
    bot = create_bot(settings)
    try:
        assert isinstance(bot, Bot)
        assert bot.token == FAKE_TOKEN
        dispatcher = create_dispatcher(db, settings)
        assert isinstance(dispatcher, Dispatcher)
        assert {r.name for r in dispatcher.sub_routers} >= ROUTERS
    finally:
        await bot.session.close()


async def test_build_app_runs_migrations(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SHIELD_STORE", "sqlite")
    settings = make_settings(tmp_path / "app.db")
    app = await build_app(settings)
    try:
        async with app.conn.execute("SELECT COUNT(*) FROM schema_migrations") as cur:
            row = await cur.fetchone()
        assert row[0] == len(list(MIGRATIONS_DIR.glob("*.sql")))
        assert {r.name for r in app.dispatcher.sub_routers} >= ROUTERS
    finally:
        await app.close()


@pytest.mark.parametrize("backend", ["pg", "typo"])
async def test_build_app_never_opens_sqlite_for_non_demo_backend(
    tmp_path, monkeypatch, backend: str
) -> None:
    monkeypatch.setenv("SHIELD_STORE", backend)
    path = tmp_path / "must-not-open.db"
    with pytest.raises(ConfigError, match="SHIELD_STORE"):
        await build_app(make_settings(path))
    assert not path.exists()


class _FakeSession:
    async def close(self) -> None:
        pass


async def test_maintenance_loop_reports_expired_and_survives_send_error(
    db: aiosqlite.Connection, monkeypatch
) -> None:
    """Фоновый таймер снимает истёкшие режимы и не падает из-за одного чата."""
    sent: list[tuple[int, str]] = []
    delivered = asyncio.Event()

    class FakeBot:
        session = _FakeSession()

        async def send_message(self, chat_id: int, text: str) -> None:
            if chat_id == -2:
                raise RuntimeError("бот не может писать в чат")
            sent.append((chat_id, text))
            delivered.set()

    class FakeLockdown:
        calls = 0

        def __init__(self, bot: object, conn: object) -> None:
            pass

        async def expire_due(self) -> list[tuple[int, str]]:
            FakeLockdown.calls += 1
            if FakeLockdown.calls == 1:
                return [(-1, "ro истёк"), (-2, "raid истёк")]
            await asyncio.sleep(0)
            return []

    monkeypatch.setattr(bot_module, "LockdownService", FakeLockdown)
    monkeypatch.setattr(bot_module, "LOCKDOWN_CHECK_SECONDS", 0.0)

    app = App(  # type: ignore[arg-type]
        settings=make_settings(), conn=db, bot=FakeBot(), dispatcher=None
    )
    app.start_maintenance()
    try:
        await asyncio.wait_for(delivered.wait(), timeout=5)
        # Цикл обслуживания теперь ещё и чистит ленту, поэтому второму проходу
        # нужно несколько оборотов планировщика: ждём по времени, не по счётчику.
        deadline = asyncio.get_running_loop().time() + 5
        while FakeLockdown.calls < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert FakeLockdown.calls >= 2  # ошибка отправки не остановила цикл
        assert sent == [(-1, "ro истёк")]
    finally:
        await app.close()

    assert app._maintenance is None


async def test_start_maintenance_is_idempotent(db: aiosqlite.Connection, monkeypatch) -> None:
    class IdleBot:
        session = _FakeSession()

    class FakeLockdown:
        def __init__(self, bot: object, conn: object) -> None:
            pass

        async def expire_due(self) -> list[tuple[int, str]]:
            await asyncio.sleep(3600)
            return []

    monkeypatch.setattr(bot_module, "LockdownService", FakeLockdown)
    app = App(  # type: ignore[arg-type]
        settings=make_settings(), conn=db, bot=IdleBot(), dispatcher=None
    )
    app.start_maintenance()
    first = app._maintenance
    try:
        app.start_maintenance()
        assert app._maintenance is first
    finally:
        await app.close()


async def test_build_app_wires_feed_actions_consumer(tmp_path, monkeypatch) -> None:
    """Потребитель очереди создан на своей БД и живёт в maintenance-задаче."""
    monkeypatch.setenv("SHIELD_STORE", "sqlite")
    path = tmp_path / "app.db"
    app = await build_app(make_settings(path))
    try:
        consumer = app.feed_actions
        assert consumer is not None
        assert consumer.db_path == path
        app.start_maintenance()
        assert app._feed_actions_task is not None
        assert app._avatar_task is not None
    finally:
        await app.close()
    assert app._feed_actions_task is None
    assert app._avatar_task is None
    # Соединение очереди закрыто вместе с приложением.
    assert consumer._conn is None
