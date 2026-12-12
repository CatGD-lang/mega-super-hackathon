"""Провенанс команд через aiogram без сети и живого PostgreSQL."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Update

from app.commands import Access
from app.db.repositories import EventRepository, Repositories
from app.handlers import manual, reports

CHAT_ID = -1001234567890
BOT_ID = 123456789
COMMAND_ID = 42
REPLY_ID = 12
ABSENT = object()


class BotAwareEvents(EventRepository):
    """PG-совместимый вход: захватывает провенанс, данные пишет в SQLite."""

    async def add(self, chat_id: int, *, bot_id: object = ABSENT, **fields: Any) -> int:
        self.provenance = bot_id
        return await super().add(chat_id, **fields)


@pytest.mark.parametrize("bot_aware", [True, False], ids=["bot-aware", "sqlite"])
@pytest.mark.parametrize(
    ("name", "args", "reply_id", "action"),
    [
        ("report", "", REPLY_ID, "report"),
        ("warn", "", REPLY_ID, "manual:warn"),
        ("mute", "", REPLY_ID, "manual:mute"),
        ("ban", "", REPLY_ID, "manual:ban"),
        ("kick", "", REPLY_ID, "manual:kick"),
        ("dm", "", REPLY_ID, "manual:dm"),
        ("warn", "12345", None, "manual:warn"),
    ],
)
async def test_command_event_origin(
    db: aiosqlite.Connection,
    monkeypatch: pytest.MonkeyPatch,
    bot_aware: bool,
    name: str,
    args: str,
    reply_id: int | None,
    action: str,
) -> None:
    async def get_chat_member(self: Bot, chat_id: int, user_id: int) -> SimpleNamespace:
        return SimpleNamespace(status="creator" if user_id == self.id else "member")

    monkeypatch.setattr(Bot, "get_chat_member", get_chat_member)
    for method in (
        "delete_message",
        "restrict_chat_member",
        "ban_chat_member",
        "unban_chat_member",
    ):
        monkeypatch.setattr(Bot, method, AsyncMock(return_value=True))

    repos = Repositories.from_connection(db)
    if bot_aware:
        repos = replace(repos, events=BotAwareEvents(db))
    dispatcher = Dispatcher()
    module = reports if name == "report" else manual
    dispatcher.message.register(getattr(module, f"cmd_{name}"), Command(name))
    chat = {"id": CHAT_ID, "type": "supergroup", "title": "Чат"}
    message = {
        "message_id": COMMAND_ID,
        "date": 1_800_000_000,
        "chat": chat,
        "from": {"id": 10, "is_bot": False, "first_name": "Модератор"},
        "text": f"/{name} {args}".strip(),
        "bot_id": 999,
    }
    if reply_id is not None:
        message["reply_to_message"] = {
            "message_id": reply_id,
            "date": 1_800_000_000,
            "chat": chat,
            "from": {"id": 12345, "is_bot": False, "first_name": "Участник"},
            "text": "Сообщение",
            "bot_id": 998,
        }
    update = Update.model_validate({"update_id": 1, "message": message})
    async with Bot(f"{BOT_ID}:fake-token").context() as bot:
        await dispatcher.feed_update(
            bot,
            update,
            repos=repos,
            db=db,
            access=Access.ADMIN,
            moderation=SimpleNamespace(executor=SimpleNamespace(execute=AsyncMock())),
        )

    [event] = await repos.events.recent(chat_id=CHAT_ID)
    assert (event.action, event.message_id, event.user_id) == (action, reply_id, 12345)
    if isinstance(repos.events, BotAwareEvents):
        assert repos.events.provenance == (BOT_ID if reply_id is not None else ABSENT)
