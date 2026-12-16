"""Команда рейтинга и независимые настройки его показа в группе."""

from __future__ import annotations

import re

import aiosqlite
from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed
from app.services.manual import ManualError, TargetRef, message_args, resolve_target
from app.services.rating import RatingService, render

USAGE = (
    "💬 Укажите участника: <code>/rating @username</code> или <code>/rating ID</code>.\n"
    "Можно отправить команду ответом на сообщение участника."
)
GROUP_TYPES = {"group", "supergroup"}


@handler("rating")
async def cmd_rating(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    db: aiosqlite.Connection | None = None,
    access: Access | None = None,
) -> None:
    if not await ensure_allowed(message, bot, get_spec("rating"), access, repos.staff):
        return
    if message.chat.type not in GROUP_TYPES:
        return
    if db is None:
        await message.answer("⚠️ Рейтинг недоступен.")
        return
    service = RatingService(db)
    chat_id = message.chat.id
    if not (await service.settings(chat_id)).lookup:
        await message.answer("В этом чате просмотр рейтинга по команде отключён.")
        return
    args, ref = message_args(message, command.args)
    if args:
        if ref is None and re.fullmatch(r"[0-9]{1,16}", args) and 0 < int(args) < 2**52:
            ref = TargetRef(user_id=int(args))
        elif ref is None and re.fullmatch(r"@[a-zA-Z0-9_]{1,32}", args):
            ref = TargetRef(username=args[1:])
        else:
            await message.answer(USAGE)
            return
    try:
        target = await resolve_target(message, ref, repos.seen_users)
    except ManualError as exc:
        await message.answer(exc.text if ref is not None else USAGE)
        return
    await message.answer(render(target, await service.get(chat_id, target.user_id)))


@handler("ratingsettings")
async def cmd_rating_settings(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    db: aiosqlite.Connection | None = None,
    access: Access | None = None,
) -> None:
    if not await ensure_allowed(message, bot, get_spec("ratingsettings"), access, repos.staff):
        return
    if message.chat.type not in GROUP_TYPES:
        return
    if db is None:
        await message.answer("⚠️ Рейтинг недоступен.")
        return
    service = RatingService(db)
    chat_id = message.chat.id
    match (command.args or "").lower().split():
        case []:
            pass
        case ["lookup", "on" | "off" as state]:
            await service.configure(chat_id, "lookup", state == "on")
        case ["join", "on" | "off" as state]:
            await service.configure(chat_id, "join", state == "on")
        case _:
            await message.answer("💬 Формат: <code>/ratingsettings lookup|join on|off</code>")
            return
    settings = await service.settings(chat_id)
    await message.answer(
        "<b>Настройки рейтинга чата</b>\n\n"
        f"▫️ Просмотр по команде (lookup): {'вкл' if settings.lookup else 'выкл'}\n"
        f"▫️ Показ при первом вступлении (join): {'вкл' if settings.join else 'выкл'}"
    )
