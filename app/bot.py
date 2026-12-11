"""Сборка приложения: Bot, Dispatcher, БД, middleware и роутеры."""

from __future__ import annotations

import importlib
from dataclasses import dataclass

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.database import connect, init_db
from app.db.repositories import PendingDeleteRepository, Repositories
from app.handlers import admin, commands, members, membership, moderation
from app.handlers.errors import on_error
from app.middlewares.context import ContextMiddleware
from app.middlewares.logging import LoggingMiddleware
from app.middlewares.seen_users import SeenUsersMiddleware
from app.services.actions import ActionExecutor
from app.services.cooldown import Cooldown
from app.services.moderation import ModerationService
from app.services.telegram_executor import TelegramActionExecutor
from app.utils.settings import Settings

# Одно уведомление на пару (чат, автор) не чаще раза в 30 секунд.
NOTIFY_COOLDOWN_SECONDS = 30
# Необязательные модули с собственным роутером (подключаются, если файл существует).
EXTRA_ROUTER_MODULES = ("portal", "lockdown", "queue")


@dataclass(slots=True)
class App:
    settings: Settings
    conn: aiosqlite.Connection
    bot: Bot
    dispatcher: Dispatcher
    executor: TelegramActionExecutor | None = None

    async def close(self) -> None:
        if self.executor is not None:
            await self.executor.close()
        await self.bot.session.close()
        await self.conn.close()


def create_bot(settings: Settings) -> Bot:
    """Создать Bot с HTML-разметкой по умолчанию."""
    return Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def create_moderation_service(
    conn: aiosqlite.Connection,
    *,
    executor: ActionExecutor | None = None,
) -> ModerationService:
    """Собрать сервис модерации с общими для процесса кешами."""
    return ModerationService(
        create_manager(load_ruleset()),
        Repositories.from_connection(conn),
        executor=executor,
        notify_cooldown=Cooldown(interval=NOTIFY_COOLDOWN_SECONDS),
    )


def create_dispatcher(
    conn: aiosqlite.Connection,
    settings: Settings,
    *,
    executor: ActionExecutor | None = None,
) -> Dispatcher:
    """Собрать Dispatcher: middleware, роутеры и обработчик ошибок."""
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(LoggingMiddleware())
    dispatcher.update.outer_middleware(
        ContextMiddleware(conn, settings, create_moderation_service(conn, executor=executor))
    )
    # Внешний middleware сообщений: запоминает участников до команд и модерации.
    dispatcher.message.outer_middleware(SeenUsersMiddleware())
    dispatcher.include_router(commands.build_router())
    dispatcher.include_router(admin.build_router())
    dispatcher.include_router(membership.build_router())
    dispatcher.include_router(members.build_router())
    # Дополнительные роутеры (события участников и т.п.): любой модуль app/handlers/<имя>.py
    # с функцией build_router() из списка EXTRA_ROUTER_MODULES подключается до модерации.
    for module_name in EXTRA_ROUTER_MODULES:
        try:
            module = importlib.import_module(f"app.handlers.{module_name}")
        except ModuleNotFoundError:
            continue
        build = getattr(module, "build_router", None)
        if build is not None:
            dispatcher.include_router(build())
    dispatcher.include_router(moderation.build_router())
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
    executor = TelegramActionExecutor(
        bot, notice_ttl=settings.notice_ttl, store=PendingDeleteRepository(conn)
    )
    # Добираем удаления, оставшиеся с прошлого запуска.
    await executor.start()
    return App(
        settings=settings,
        conn=conn,
        bot=bot,
        dispatcher=create_dispatcher(conn, settings, executor=executor),
        executor=executor,
    )
