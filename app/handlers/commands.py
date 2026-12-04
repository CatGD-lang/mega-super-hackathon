"""Базовые команды каркаса: /start, /help, /ping, /id, /health."""

from __future__ import annotations

import aiosqlite
from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from app import __version__
from app.texts import ru


def build_router() -> Router:
    """Новый роутер на каждую сборку приложения (удобно для тестов)."""
    router = Router(name="commands")
    router.message.register(cmd_start, CommandStart())
    router.message.register(cmd_help, Command("help"))
    router.message.register(cmd_ping, Command("ping"))
    router.message.register(cmd_id, Command("id"))
    router.message.register(cmd_health, Command("health"))
    return router


async def cmd_start(message: Message) -> None:
    await message.answer(ru.START.format(version=__version__))


async def cmd_help(message: Message) -> None:
    await message.answer(ru.HELP)


async def cmd_ping(message: Message) -> None:
    await message.answer(ru.PONG)


async def cmd_id(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else "—"
    await message.answer(
        ru.ID.format(
            chat_id=message.chat.id,
            chat_type=message.chat.type,
            user_id=user_id,
        )
    )


async def cmd_health(
    message: Message,
    db: aiosqlite.Connection,
) -> None:
    try:
        async with db.execute("SELECT COUNT(*) AS n FROM chats") as cur:
            chats = (await cur.fetchone())["n"]
        async with db.execute("SELECT COUNT(*) AS n FROM events") as cur:
            events = (await cur.fetchone())["n"]
    except Exception:
        await message.answer(ru.HEALTH_FAIL)
        return

    await message.answer(
        ru.HEALTH.format(
            version=__version__,
            chats=chats,
            events=events,
        )
    )
