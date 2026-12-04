"""Сборка приложения: Bot, Dispatcher, БД, middleware и роутеры."""

from __future__ import annotations

from dataclasses import dataclass

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.db.database import connect, init_db
from app.handlers import commands, membership
from app.handlers.errors import on_error
from app.middlewares.context import ContextMiddleware
from app.middlewares.logging import LoggingMiddleware
from app.utils.settings import Settings


@dataclass(slots=True)
class App:
    settings: Settings
    conn: aiosqlite.Connection
    bot: Bot
    dispatcher: Dispatcher

    async def close(self) -> None:
        await self.bot.session.close()
        await self.conn.close()


def create_bot(settings: Settings) -> Bot:
    """Создать Bot с HTML-разметкой по умолчанию."""
    return Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def create_dispatcher(conn: aiosqlite.Connection, settings: Settings) -> Dispatcher:
    """Собрать Dispatcher: middleware, роутеры и обработчик ошибок."""
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(LoggingMiddleware())
    dispatcher.update.outer_middleware(ContextMiddleware(conn, settings))
    dispatcher.include_router(commands.build_router())
    dispatcher.include_router(membership.build_router())
    dispatcher.errors.register(on_error)
    return dispatcher


async def build_app(settings: Settings) -> App:
    """Открыть БД, применить миграции и собрать приложение."""
    conn = await connect(settings.database_path)
    try:
        await init_db(conn)
        bot = create_bot(settings)
    except Exception:
        await conn.close()
        raise
    return App(
        settings=settings,
        conn=conn,
        bot=bot,
        dispatcher=create_dispatcher(conn, settings),
    )
