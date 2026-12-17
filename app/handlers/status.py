"""Сведения об участнике ``status``: дата входа, активные варны, действующие наказания.

Цель находится так же, как у ручных санкций (реплай, @ник, id). Команда
только читает БД, в Telegram ничего не меняет. Права — по реестру команд.
Хендлер вешается на реестр командой ``@handler`` (роутера у модуля нет).
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.repositories import PunishmentRecord, Repositories
from app.filters.roles import ensure_allowed
from app.handlers.manual import _say
from app.services.manual import ManualError, Target, message_args, parse_args, resolve_target
from app.texts import status as texts
from app.utils.punishment_pages import render_punishment_pages


def format_date(timestamp: int | None) -> str:
    """Дата для ответа (UTC); None — нет данных."""
    if timestamp is None:
        return texts.STATUS_UNKNOWN_DATE
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime(texts.STATUS_DATE_FORMAT)


def format_punishments(records: list[PunishmentRecord]) -> list[str]:
    if not records:
        return [texts.STATUS_NO_PUNISHMENTS]
    parts = []
    for record in records:
        until = (
            texts.STATUS_UNTIL.format(date=format_date(record.until))
            if record.until is not None
            else texts.STATUS_FOREVER
        )
        kind = texts.KIND_LABELS.get(record.kind, "неизвестное ограничение")
        parts.append(texts.STATUS_PUNISHMENT.format(kind=kind, until=until))
    return parts


async def render_status(
    repos: Repositories, chat_id: int, target: Target, *, now: int | None = None
) -> list[str]:
    """Сообщения карточки участника по данным БД."""
    moment = int(time.time()) if now is None else int(now)
    seen = await repos.seen_users.get(chat_id, target.user_id)
    joined = None
    if seen is not None:
        joined = seen.joined_at if seen.joined_at is not None else seen.first_seen
    warns = await repos.warnings.count_active(chat_id, target.user_id, now=moment)
    active = await repos.punishments.list_active(chat_id, target.user_id, now=moment)

    def render(punishments: str) -> str:
        return texts.STATUS_CARD.format(
            who=target.mention,
            user_id=target.user_id,
            joined=format_date(joined),
            warns=warns,
            punishments=punishments,
        )

    return render_punishment_pages(render, format_punishments(active))


def _has_reply(message: Message) -> bool:
    reply = getattr(message, "reply_to_message", None)
    return (
        reply is not None
        and getattr(reply, "forum_topic_created", None) is None
        and getattr(reply, "from_user", None) is not None
    )


@handler("status")
async def cmd_status(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``status [цель]``: сведения об участнике (ответом, @ником или id)."""
    if not await ensure_allowed(message, bot, get_spec("status"), access):
        return
    args, mention = message_args(message, command.args)
    try:
        parsed = parse_args(args, allow_duration=False, allow_target=not _has_reply(message))
        target = await resolve_target(message, mention or parsed.ref, repos.seen_users)
    except ManualError as exc:
        await _say(message, moderation, exc.text)
        return
    for page in await render_status(repos, message.chat.id, target):
        await _say(message, moderation, page)
