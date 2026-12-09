"""chat_member доходит и до seen_users, и до режима атаки (lockdown).

Роутер members подключён раньше lockdown и ловит каждое chat_member без
фильтра. Если бы он не отдавал событие дальше, ``kickall`` никогда бы не
срабатывал.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import aiosqlite
import pytest
from aiogram import Bot
from aiogram.types import (
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    Update,
    User,
)

from app.bot import create_dispatcher
from app.db.repositories import Repositories
from app.handlers import lockdown
from app.utils.settings import Settings

FAKE_TOKEN = "123456789:" + "A" * 35
CHAT_ID = -1002
NEWBIE = User(id=7, is_bot=False, first_name="Alice", username="alice")


def join_update() -> Update:
    return Update(
        update_id=10,
        chat_member=ChatMemberUpdated(
            chat=Chat(id=CHAT_ID, type="supergroup", title="Чат"),
            from_user=NEWBIE,
            date=datetime.now(UTC),
            old_chat_member=ChatMemberLeft(user=NEWBIE),
            new_chat_member=ChatMemberMember(user=NEWBIE),
        ),
    )


async def test_join_reaches_seen_users_and_lockdown(
    db: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, int]] = []

    async def fake_on_join(self, chat_id, user, *, added_by=None, new_status=None):  # noqa: ANN001
        calls.append((chat_id, user.id))
        return SimpleNamespace(text=None, expired_text=None)

    monkeypatch.setattr(lockdown.LockdownService, "on_join", fake_on_join)
    dispatcher = create_dispatcher(db, Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()))
    bot = Bot(token=FAKE_TOKEN)
    try:
        await dispatcher.feed_update(bot, join_update())
    finally:
        await bot.session.close()

    assert calls == [(CHAT_ID, NEWBIE.id)]
    row = await Repositories.from_connection(db).seen_users.get(CHAT_ID, NEWBIE.id)
    assert row is not None and row.username == "alice"
