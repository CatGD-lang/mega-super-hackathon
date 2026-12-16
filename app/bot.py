"""Сборка приложения: Bot, Dispatcher, БД, middleware и роутеры."""

from __future__ import annotations

import asyncio
import importlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.analysis.llm import LLMConfig, make_router
from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.backend import PG, ConfigError, parse_backend
from app.db.database import connect, init_db
from app.db.repositories import PendingDeleteRepository, Repositories
from app.handlers import admin, commands, members, membership, moderation
from app.handlers.errors import on_error
from app.middlewares.context import ContextMiddleware
from app.middlewares.feed_capture import FeedCaptureMiddleware
from app.middlewares.logging import LoggingMiddleware
from app.middlewares.seen_users import SeenUsersMiddleware
from app.services.actions import ActionExecutor
from app.services.cooldown import Cooldown
from app.services.feed import FeedCaptureService, purge_feed
from app.services.feed_actions import FeedActionConsumer
from app.services.feed_delivery import FeedPublisher
from app.services.feed_policy import PURGE_INTERVAL_SECONDS
from app.services.lockdown import LockdownService
from app.services.moderation import ModerationService
from app.services.profile_avatar import POLL_SECONDS as AVATAR_POLL_SECONDS
from app.services.profile_avatar import refresh_avatars
from app.services.telegram_executor import TelegramActionExecutor
from app.utils.settings import Settings

logger = logging.getLogger(__name__)

# Одно уведомление на пару (чат, автор) не чаще раза в 30 секунд.
NOTIFY_COOLDOWN_SECONDS = 30
# Как часто проверять, не истёк ли таймер /ro, /lockdown, /raid.
LOCKDOWN_CHECK_SECONDS = 60.0
# Необязательные модули с собственным роутером (подключаются, если файл существует).
EXTRA_ROUTER_MODULES = ("portal", "lockdown", "queue")


@dataclass(slots=True)
class App:
    settings: Settings
    conn: aiosqlite.Connection
    bot: Bot
    dispatcher: Dispatcher
    executor: TelegramActionExecutor | None = None
    # LLM-роутер процесса; ``None`` при ``AI_ENABLED=false`` (по умолчанию).
    router: object | None = None
    # Захват сообщений в ленту демо-сайта; ``None``, если лента не собиралась.
    feed: FeedCaptureService | None = None
    # Потребитель очереди ручных действий ленты; ``None`` в точечных сборках.
    feed_actions: FeedActionConsumer | None = None
    sync_avatars: bool = False
    _maintenance: asyncio.Task[None] | None = None
    _feed_actions_task: asyncio.Task[None] | None = None
    _avatar_task: asyncio.Task[None] | None = None

    def start_maintenance(self) -> None:
        """Фоновые задачи: снятие истёкших блокировок без участия админа.

        ``on_startup`` снимает просроченные режимы только при запуске;
        если бот работал, когда таймер /ro истёк, чат оставался закрытым
        до следующего вступления участника.
        """
        if self._maintenance is None:
            self._maintenance = asyncio.create_task(self._expire_loop())
        if self.feed_actions is not None and self._feed_actions_task is None:
            self._feed_actions_task = asyncio.create_task(self._feed_actions_loop())
        if self.sync_avatars and self._avatar_task is None:
            self._avatar_task = asyncio.create_task(self._avatar_loop())

    async def _avatar_loop(self) -> None:
        while True:
            try:
                # Отдельное соединение: кеш не коммитит работу модерации.
                conn = await connect(self.settings.database_path)
                try:
                    await refresh_avatars(self.bot, conn)
                finally:
                    await conn.close()
            except Exception:
                logger.exception("не удалось обновить кеш аватаров портала")
            await asyncio.sleep(AVATAR_POLL_SECONDS)

    async def _feed_actions_loop(self) -> None:
        """Единственный потребитель очереди: отдельное соединение и свои паузы."""
        assert self.feed_actions is not None
        try:
            await self.feed_actions.run_forever()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("цикл ручных действий ленты остановился")

    async def _expire_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_feed_purge = loop.time()
        while True:
            if loop.time() >= next_feed_purge:
                try:
                    if self.feed is not None:
                        # Не коммитим транзакции обработчиков и загрузчиков медиа.
                        conn = await connect(self.settings.database_path)
                        try:
                            await purge_feed(conn)
                        finally:
                            await conn.close()
                    else:
                        await purge_feed(self.conn)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("не удалось почистить ленту сообщений")
                next_feed_purge = loop.time() + PURGE_INTERVAL_SECONDS
            await asyncio.sleep(LOCKDOWN_CHECK_SECONDS)
            try:
                expired = await LockdownService(self.bot, self.conn).expire_due()
                for chat_id, text in expired:
                    try:
                        await self.bot.send_message(chat_id, text)
                    except Exception:
                        logger.exception("не удалось сообщить о снятии режима в чате %s", chat_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("не удалось проверить истёкшие режимы чатов")

    async def close(self) -> None:
        if self._avatar_task is not None:
            self._avatar_task.cancel()
            try:
                await self._avatar_task
            except asyncio.CancelledError:
                pass
            self._avatar_task = None
        if self._feed_actions_task is not None:
            self._feed_actions_task.cancel()
            try:
                await self._feed_actions_task
            except asyncio.CancelledError:
                pass
            self._feed_actions_task = None
        if self.feed_actions is not None:
            await self.feed_actions.close()
        if self.feed is not None:
            # Незавершённые загрузки медиа держат соединение: снимаем их до conn.
            await self.feed.close()
        if self._maintenance is not None:
            self._maintenance.cancel()
            try:
                await self._maintenance
            except asyncio.CancelledError:
                pass
            self._maintenance = None
        if self.executor is not None:
            await self.executor.close()
        if self.router is not None:
            aclose = getattr(self.router, "aclose", None)
            if aclose is not None:
                await aclose()
            self.router = None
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
    llm_router: object | None = None,
) -> ModerationService:
    """Собрать сервис модерации с общими для процесса кешами.

    ``llm_router`` подключается только при ``AI_ENABLED=true``: без роутера
    анализ остаётся чисто эвристическим и работает байт-в-байт как раньше.
    """
    return ModerationService(
        create_manager(load_ruleset(), llm_router=llm_router),
        Repositories.from_connection(conn, platform="telegram"),
        executor=executor,
        notify_cooldown=Cooldown(interval=NOTIFY_COOLDOWN_SECONDS),
    )


def create_llm_router() -> object | None:
    """Создать LLM-роутер по окружению; ``None``, если ``AI_ENABLED`` выключен.

    Ошибка конфигурации (включили ``AI_ENABLED`` без ``AI_BASE_URL``/модели)
    не должна валить запуск бота: пишем ошибку и работаем на правилах.
    """
    try:
        config = LLMConfig.from_env()
    except Exception:
        logger.exception("некорректная конфигурация LLM — работаем на правилах")
        return None
    if not config.enabled:
        return None
    try:
        return make_router(config)
    except Exception:
        logger.exception("не удалось создать LLM-роутер — работаем на правилах")
        return None


def create_dispatcher(
    conn: aiosqlite.Connection,
    settings: Settings,
    *,
    executor: ActionExecutor | None = None,
    llm_router: object | None = None,
    feed: FeedCaptureService | None = None,
) -> Dispatcher:
    """Собрать Dispatcher: middleware, роутеры и обработчик ошибок."""
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(LoggingMiddleware())
    dispatcher.update.outer_middleware(
        ContextMiddleware(
            conn,
            settings,
            create_moderation_service(conn, executor=executor, llm_router=llm_router),
        )
    )
    # Захват ленты демо-сайта — до всех фильтров и хендлеров: новое сообщение
    # группы должно попасть в ленту, что бы дальше с ним ни решила модерация.
    # SQLite-демо бэкенд обязателен (рантайм бота иного не открывает), allowlist
    # ``ALLOWED_CHAT_IDS`` middleware читает из настроек каждого апдейта.
    # Без готового сервиса (--check, точечные тесты) лента пишет текст, но не
    # медиа: скачивать нечем.
    capture = feed if feed is not None else FeedCaptureService(conn)
    dispatcher.message.outer_middleware(FeedCaptureMiddleware(capture))
    dispatcher.edited_message.outer_middleware(FeedCaptureMiddleware(capture, edited=True))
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


def validate_bot_backend(env: Mapping[str, str] | None = None) -> None:
    """Refuse a split bot/site deployment until the PG bot runtime is wired."""
    if parse_backend(env) == PG:
        raise ConfigError(
            "SHIELD_STORE=pg: рантайм бота ещё не поддерживает PostgreSQL; "
            "SQLite открыт не будет. Для локального демо задайте SHIELD_STORE=sqlite."
        )


async def build_app(settings: Settings) -> App:
    """Открыть БД, применить миграции и собрать приложение."""
    validate_bot_backend()
    conn = await connect(settings.database_path)
    try:
        await init_db(conn)
        bot = create_bot(settings)
    except Exception:
        await conn.close()
        raise
    executor = TelegramActionExecutor(
        bot,
        notice_ttl=settings.notice_ttl,
        store=PendingDeleteRepository(conn, platform="telegram"),
    )
    # Добираем удаления, оставшиеся с прошлого запуска.
    await executor.start()
    router = create_llm_router()
    feed = FeedCaptureService(conn, bot=bot, publisher=FeedPublisher.from_env())
    # Очередь ручных действий живёт на отдельном соединении: её транзакция
    # захвата не конкурирует с записями репозиториев/ленты этого процесса.
    feed_actions = FeedActionConsumer(
        bot,
        db_path=settings.database_path,
        allowed_chat_ids=settings.allowed_chat_ids,
    )
    return App(
        settings=settings,
        conn=conn,
        bot=bot,
        dispatcher=create_dispatcher(
            conn, settings, executor=executor, llm_router=router, feed=feed
        ),
        executor=executor,
        router=router,
        feed=feed,
        feed_actions=feed_actions,
        sync_avatars=True,
    )
