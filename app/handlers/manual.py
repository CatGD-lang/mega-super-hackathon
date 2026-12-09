"""Ручная модерация: mute, unmute, ban, unban, kick, warn, unwarn, dm.

Хендлер только проверяет права вызова, разбирает аргументы и находит цель;
санкции, защита админов и запись в БД — в ``app.services.manual``.
Хендлеры вешаются на реестр команд декоратором ``@handler`` (см.
``app.commands``), роутера у модуля нет.
"""

from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed
from app.services.actions import ActionKind, ModerationAction
from app.services.manual import (
    ManualError,
    ManualService,
    ParsedArgs,
    Target,
    message_args,
    parse_args,
    resolve_target,
)
from app.services.strikes import DEFAULT_WARN_TTL
from app.texts import ru


def _moderator_id(message: Message) -> int | None:
    """Кто выдал санкцию; для анонимного админа (от имени чата) — None."""
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and sender_chat.id == message.chat.id:
        return None
    user = message.from_user
    return user.id if user is not None else None


async def _say(message: Message, moderation: Any, text: str | None) -> None:
    """Короткий ответ в чат: через исполнитель (он сам удалит по NOTICE_TTL)."""
    if not text:
        return
    executor = getattr(moderation, "executor", None)
    if executor is not None:
        await executor.execute(
            ModerationAction(kind=ActionKind.NOTIFY_ADMINS, chat_id=message.chat.id, text=text)
        )
    else:
        await message.answer(text)


def _service(bot: Bot, repos: Repositories, moderation: Any) -> ManualService:
    ttl = getattr(moderation, "warn_ttl", DEFAULT_WARN_TTL)
    return ManualService(bot, repos, warn_ttl=ttl)


async def _prepare(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any,
    access: Access | None,
    name: str,
    *,
    allow_duration: bool,
) -> tuple[Target, ParsedArgs] | None:
    """Права вызова, аргументы и цель; None — ответ уже отправлен."""
    if not await ensure_allowed(message, bot, get_spec(name), access):
        return None
    try:
        reply = getattr(message, "reply_to_message", None)
        has_reply = reply is not None and getattr(reply, "forum_topic_created", None) is None
        args, mention = message_args(message, command.args)
        parsed = parse_args(
            args,
            allow_duration=allow_duration,
            allow_target=not (has_reply and getattr(reply, "from_user", None) is not None),
        )
        ref = mention or parsed.ref
        target = await resolve_target(message, ref, repos.seen_users)
    except ManualError as exc:
        await _say(message, moderation, exc.text)
        return None
    return target, parsed


@handler("mute")
async def cmd_mute(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``mute [срок] [цель] [причина]``; без срока — бессрочно."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "mute", allow_duration=True
    )
    if prepared is None:
        return
    target, parsed = prepared
    outcome = await _service(bot, repos, moderation).mute(
        message.chat.id,
        target,
        moderator_id=_moderator_id(message),
        duration=parsed.duration,
        reason=parsed.reason,
        message_id=_reply_id(message),
    )
    await _say(message, moderation, outcome.text)


@handler("unmute")
async def cmd_unmute(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``unmute [цель]``: вернуть права по умолчанию чата."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "unmute", allow_duration=False
    )
    if prepared is None:
        return
    outcome = await _service(bot, repos, moderation).unmute(
        message.chat.id, prepared[0], moderator_id=_moderator_id(message)
    )
    await _say(message, moderation, outcome.text)


@handler("ban")
async def cmd_ban(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``ban [срок] [цель] [причина]``; без срока — навсегда."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "ban", allow_duration=True
    )
    if prepared is None:
        return
    target, parsed = prepared
    outcome = await _service(bot, repos, moderation).ban(
        message.chat.id,
        target,
        moderator_id=_moderator_id(message),
        duration=parsed.duration,
        reason=parsed.reason,
        message_id=_reply_id(message),
    )
    await _say(message, moderation, outcome.text)


@handler("unban")
async def cmd_unban(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``unban [цель]``."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "unban", allow_duration=False
    )
    if prepared is None:
        return
    outcome = await _service(bot, repos, moderation).unban(
        message.chat.id, prepared[0], moderator_id=_moderator_id(message)
    )
    await _say(message, moderation, outcome.text)


@handler("kick")
async def cmd_kick(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``kick [цель] [причина]``: бан и сразу разбан."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "kick", allow_duration=False
    )
    if prepared is None:
        return
    target, parsed = prepared
    outcome = await _service(bot, repos, moderation).kick(
        message.chat.id,
        target,
        moderator_id=_moderator_id(message),
        reason=parsed.reason,
        message_id=_reply_id(message),
    )
    await _say(message, moderation, outcome.text)


@handler("warn")
async def cmd_warn(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``warn [цель] [причина]``: ручной варн с той же эскалацией, что у автоконвейера."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "warn", allow_duration=False
    )
    if prepared is None:
        return
    target, parsed = prepared
    outcome = await _service(bot, repos, moderation).warn(
        message.chat.id,
        target,
        moderator_id=_moderator_id(message),
        reason=parsed.reason,
        message_id=_reply_id(message),
    )
    await _say(message, moderation, outcome.text)


@handler("unwarn")
async def cmd_unwarn(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``unwarn [цель]``: снять все активные варны."""
    prepared = await _prepare(
        message, command, bot, repos, moderation, access, "unwarn", allow_duration=False
    )
    if prepared is None:
        return
    outcome = await _service(bot, repos, moderation).unwarn(
        message.chat.id, prepared[0], moderator_id=_moderator_id(message)
    )
    await _say(message, moderation, outcome.text)


@handler("dm")
async def cmd_dm(
    message: Message,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``dm`` ответом: удалить сообщение и саму команду (если есть права)."""
    if not await ensure_allowed(message, bot, get_spec("dm"), access):
        return
    reply = getattr(message, "reply_to_message", None)
    if reply is None or getattr(reply, "forum_topic_created", None) is not None:
        await _say(message, moderation, ru.MANUAL_DM_NEEDS_REPLY)
        return
    author = getattr(reply, "from_user", None)
    outcome = await _service(bot, repos, moderation).delete_messages(
        message.chat.id,
        message_id=reply.message_id,
        command_message_id=message.message_id,
        author_id=author.id if author is not None else None,
        moderator_id=_moderator_id(message),
    )
    await _say(message, moderation, outcome.text)


def _reply_id(message: Message) -> int | None:
    """Сообщение, из-за которого выдана санкция (реплай), для журнала."""
    reply = getattr(message, "reply_to_message", None)
    return getattr(reply, "message_id", None) if reply is not None else None
