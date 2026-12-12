"""Закрытие чата (/ro, /rooff) и режим атаки (/kickall, /kickalloff).

Команды вешаются на реестр декоратором ``@handler``; ``build_router()``
даёт роутер событий вступления (chat_member) и проверку сроков при старте.
Логика и БД — в ``app.services.lockdown``.
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
from aiogram import Bot, Router
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, CommandObject
from aiogram.types import ChatMemberUpdated, Message

from app.commands import Access, get_spec, handler
from app.db.pg.lockdown import PgLockdownStore
from app.db.pg.moderation import PgStore
from app.db.repositories import Repositories
from app.db.sqlite_store import SqliteStore
from app.filters.roles import ensure_allowed
from app.services.actions import ActionKind, ModerationAction
from app.services.lockdown import DEFAULT_RAID_SECONDS, LockdownService
from app.texts import lockdown as texts
from app.utils.duration import DurationError, parse_duration

logger = logging.getLogger(__name__)


def build_service(
    bot: Bot,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
    db: aiosqlite.Connection | None = None,
) -> LockdownService:
    """Собрать порты из уже выбранного бэкенда; новых соединений не открываем."""
    if isinstance(repos, PgStore):
        return LockdownService(bot, PgLockdownStore(repos.pool), events=repos.events)
    if isinstance(repos, SqliteStore):
        return LockdownService(bot, repos.conn, events=repos.events)
    if (repos is None or isinstance(repos, Repositories)) and db is not None:
        return LockdownService(bot, db)
    raise RuntimeError("не настроено хранилище lockdown")


def _moderator_id(message: Message) -> int | None:
    """Кто включил режим; анонимный админ (от имени чата) — None."""
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and sender_chat.id == message.chat.id:
        return None
    user = message.from_user
    return user.id if user is not None else None


async def _say(bot: Any, chat_id: int, moderation: Any, text: str | None) -> None:
    """Сообщение в чат через исполнитель (он сам удалит по NOTICE_TTL)."""
    if not text:
        return
    executor = getattr(moderation, "executor", None)
    if executor is not None:
        await executor.execute(
            ModerationAction(kind=ActionKind.NOTIFY_ADMINS, chat_id=chat_id, text=text)
        )
    else:
        await bot.send_message(chat_id, text, disable_notification=True)


async def _duration(
    message: Message, bot: Any, moderation: Any, args: str | None
) -> tuple[bool, int | None]:
    """(успех, срок в секундах или None, если срок не указан)."""
    if not args or not args.strip():
        return True, None
    try:
        return True, parse_duration(args)
    except DurationError as exc:
        await _say(bot, message.chat.id, moderation, texts.BAD_DURATION.format(error=exc))
        return False, None


@handler("ro")
async def cmd_ro(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
) -> None:
    """``ro [срок]``: закрыть чат (пишут только админы); без срока — до /rooff."""
    if not await ensure_allowed(message, bot, get_spec("ro"), access):
        return
    ok, duration = await _duration(message, bot, moderation, command.args)
    if not ok:
        return
    text = await build_service(bot, repos=repos, db=db).close_chat(
        message.chat.id, moderator_id=_moderator_id(message), duration=duration
    )
    await _say(bot, message.chat.id, moderation, text)


@handler("rooff")
async def cmd_rooff(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
) -> None:
    """``rooff``: вернуть сохранённые права (или права по умолчанию)."""
    if not await ensure_allowed(message, bot, get_spec("rooff"), access):
        return
    text = await build_service(bot, repos=repos, db=db).open_chat(
        message.chat.id, moderator_id=_moderator_id(message)
    )
    await _say(bot, message.chat.id, moderation, text)


@handler("kickall")
async def cmd_kickall(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
) -> None:
    """``kickall [срок]``: исключать всех новых участников; по умолчанию на час."""
    if not await ensure_allowed(message, bot, get_spec("kickall"), access):
        return
    ok, duration = await _duration(message, bot, moderation, command.args)
    if not ok:
        return
    text = await build_service(bot, repos=repos, db=db).start_raid(
        message.chat.id,
        moderator_id=_moderator_id(message),
        duration=duration or DEFAULT_RAID_SECONDS,
    )
    await _say(bot, message.chat.id, moderation, text)


@handler("kickalloff")
async def cmd_kickalloff(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
) -> None:
    """``kickalloff``: выключить режим атаки и показать счётчик."""
    if not await ensure_allowed(message, bot, get_spec("kickalloff"), access):
        return
    text = await build_service(bot, repos=repos, db=db).stop_raid(
        message.chat.id, moderator_id=_moderator_id(message)
    )
    await _say(bot, message.chat.id, moderation, text)


async def on_member_joined(
    event: ChatMemberUpdated,
    bot: Bot,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
) -> None:
    """Вступление участника: в режиме атаки — кик (если он не защищён)."""
    member = event.new_chat_member
    actor = getattr(event, "from_user", None)
    result = await build_service(bot, repos=repos, db=db).on_join(
        event.chat.id,
        member.user,
        added_by=actor.id if actor is not None else None,
        new_status=getattr(member, "status", None),
    )
    await _say(bot, event.chat.id, moderation, result.expired_text or result.text)


def _find_storage(dispatcher: Any) -> tuple[Any, aiosqlite.Connection | None]:
    """Бэкенд из ContextMiddleware (на событии startup middleware не вызываются)."""
    for middleware in getattr(getattr(dispatcher, "update", None), "outer_middleware", ()):
        store = getattr(middleware, "store", None)
        if store is not None:
            return store, None
        conn = getattr(middleware, "conn", None)
        if isinstance(conn, aiosqlite.Connection):
            return None, conn
    return None, None


async def on_startup(
    bot: Bot,
    dispatcher: Any = None,
    *,
    repos: Repositories | PgStore | SqliteStore | None = None,
    db: aiosqlite.Connection | None = None,
) -> None:
    """При старте снять просроченные режимы (бот мог лежать в момент истечения)."""
    if repos is None and db is None:
        repos, db = _find_storage(dispatcher)
    if repos is None and db is None:
        return
    try:
        for chat_id, text in await build_service(bot, repos=repos, db=db).expire_due():
            await _say(bot, chat_id, None, text)
    except Exception:
        logger.exception("не удалось снять просроченные режимы чатов")


def build_router() -> Router:
    router = Router(name="lockdown")
    router.chat_member.register(
        on_member_joined, ChatMemberUpdatedFilter(member_status_changed=JOIN_TRANSITION)
    )
    router.startup.register(on_startup)
    return router
