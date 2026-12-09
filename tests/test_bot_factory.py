"""Сборка приложения без запуска polling и без сети."""

from __future__ import annotations

import aiosqlite
from aiogram import Bot, Dispatcher

from app.bot import build_app, create_bot, create_dispatcher
from app.db.database import MIGRATIONS_DIR
from app.utils.settings import Settings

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


async def test_build_app_runs_migrations(tmp_path) -> None:
    settings = make_settings(tmp_path / "app.db")
    app = await build_app(settings)
    try:
        async with app.conn.execute("SELECT COUNT(*) FROM schema_migrations") as cur:
            row = await cur.fetchone()
        assert row[0] == len(list(MIGRATIONS_DIR.glob("*.sql")))
        assert {r.name for r in app.dispatcher.sub_routers} >= ROUTERS
    finally:
        await app.close()
