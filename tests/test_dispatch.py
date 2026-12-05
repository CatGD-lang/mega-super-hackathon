"""Сквозной прогон апдейта через Dispatcher без сети.

Проверяем именно связку «фильтр -> middleware -> хендлер -> сервис ->
исполнитель». Bot создаётся с фейковым токеном, но ни один метод Bot API
не вызывается: действия складывает тестовый исполнитель.
"""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite
from aiogram import Bot
from aiogram.types import Chat, Message, Update, User

from app.bot import create_dispatcher
from app.db.repositories import Repositories
from app.services.actions import ActionKind, ModerationAction
from app.utils.settings import Settings

CHAT_ID = -1001
USER_ID = 7
FAKE_TOKEN = "123456789:" + "A" * 35
REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"
FORCED_TEXT = "t.me/recruit_example/42"


class RecordingExecutor:
    def __init__(self) -> None:
        self.actions: list[ModerationAction] = []

    async def execute(self, action: ModerationAction) -> None:
        self.actions.append(action)


def make_update(text: str, message_id: int = 10) -> Update:
    return Update(
        update_id=message_id,
        message=Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=CHAT_ID, type="supergroup", title="Тестовый чат"),
            from_user=User(
                id=USER_ID,
                is_bot=False,
                first_name="Тест",
                username="tester",
            ),
            text=text,
        ),
    )


async def test_dispatcher_sends_review_to_admins(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")

    recorder = RecordingExecutor()
    dispatcher = create_dispatcher(
        db,
        Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()),
        executor=recorder,
    )
    bot = Bot(token=FAKE_TOKEN)
    try:
        await dispatcher.feed_update(bot, make_update(REVIEW_TEXT))
    finally:
        await bot.session.close()

    assert [action.kind for action in recorder.actions] == [ActionKind.NOTIFY_ADMINS]
    events = await repos.events.recent(chat_id=CHAT_ID)
    assert events[0].verdict == "review"


async def test_dispatcher_applies_forced_block_in_auto_mode(
    db: aiosqlite.Connection,
) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.chats.update(CHAT_ID, mode="auto")

    recorder = RecordingExecutor()
    dispatcher = create_dispatcher(
        db,
        Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()),
        executor=recorder,
    )
    bot = Bot(token=FAKE_TOKEN)
    try:
        await dispatcher.feed_update(bot, make_update(FORCED_TEXT))
    finally:
        await bot.session.close()

    assert [action.kind for action in recorder.actions] == [
        ActionKind.DELETE,
        ActionKind.BAN,
        ActionKind.NOTIFY_ADMINS,
    ]
    assert recorder.actions[1].duration == 0
