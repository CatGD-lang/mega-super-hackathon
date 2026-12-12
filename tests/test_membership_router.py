"""Проверки инъекции membership через aiogram без Telegram и live PG."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import asyncpg
import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, ChatMemberLeft, ChatMemberMember, ChatMemberUpdated, Update, User

from app.db.pg.moderation import PgStore
from app.db.pg.portal import PgPortalStore
from app.handlers.membership import build_router
from app.middlewares.context import ContextMiddleware
from app.texts import ru
from app.utils.settings import Settings

CHAT_ID = -1001
OWNER_ID = 42


async def dispatch_added(monkeypatch, context, *, bot_adder=False):
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(context)
    dispatcher.include_router(build_router())
    send = AsyncMock()
    monkeypatch.setattr(Bot, "send_message", send)
    async with Bot(context.settings.bot_token).context() as bot:
        bot_user = User(id=bot.id, first_name="Shield", is_bot=True)
        event = ChatMemberUpdated(
            chat=Chat(id=CHAT_ID, type="supergroup", title="Тест"),
            from_user=User(id=OWNER_ID, first_name="Owner", is_bot=bot_adder),
            date=datetime.now(timezone.utc),
            old_chat_member=ChatMemberLeft(user=bot_user),
            new_chat_member=ChatMemberMember(user=bot_user),
        )
        await dispatcher.feed_update(bot, Update(update_id=1, my_chat_member=event))
    send.assert_awaited_once_with(CHAT_ID, ru.BOT_ADDED.format(chat_id=CHAT_ID))


@pytest.fixture
def settings():
    return Settings(bot_token="123456789:" + "A" * 35, allowed_chat_ids=())


@pytest.mark.parametrize("bot_adder, link_fails", [(False, False), (True, False), (False, True)])
async def test_sqlite_router_uses_linker_on_existing_connection(
    db, settings, monkeypatch, caplog, bot_adder, link_fails
):
    if link_fails:
        await db.execute(
            "CREATE TRIGGER broken_link BEFORE UPDATE OF added_by ON chats "
            "BEGIN SELECT RAISE(FAIL, 'link failed'); END;"
        )

    context = ContextMiddleware(db, settings)
    await dispatch_added(monkeypatch, context, bot_adder=bot_adder)

    chat = await context.repos.chats.get(CHAT_ID)
    assert chat is not None and chat.enabled
    assert chat.added_by == (None if bot_adder or link_fails else OWNER_ID)
    assert ("не удалось привязать чат" in caplog.text) is link_fails
    if link_fails:
        assert isinstance(caplog.records[-1].exc_info[1].__cause__, aiosqlite.Error)


@pytest.mark.parametrize("link_fails", [False, True])
async def test_pg_router_uses_pg_adapters_without_sqlite(settings, monkeypatch, caplog, link_fails):
    @asynccontextmanager
    async def transaction():
        yield

    conn = SimpleNamespace(
        transaction=transaction,
        fetchrow=AsyncMock(
            return_value=dict(
                chat_id=CHAT_ID,
                title="Тест",
                enabled=True,
                mode="balanced",
                review_threshold=30,
                block_threshold=70,
                max_warnings=3,
                mute_duration=0,
                ban_duration=0,
                log_channel_id=None,
                first_message_action="none",
                edit_policy="check",
                created_at=1,
                updated_at=1,
            )
        ),
        fetchval=AsyncMock(return_value=7),
        execute=AsyncMock(side_effect=asyncpg.PostgresConnectionError() if link_fails else None),
    )

    @asynccontextmanager
    async def acquire():
        yield conn

    def no_sqlite(*args, **kwargs):
        raise AssertionError("PG membership must not use SQLite")

    monkeypatch.setattr(aiosqlite, "connect", no_sqlite)
    pool = SimpleNamespace(acquire=acquire)
    context = ContextMiddleware(
        settings=settings, store=PgStore(pool), portal_store=PgPortalStore(pool)
    )
    await dispatch_added(monkeypatch, context)

    conn.fetchrow.assert_awaited_once()
    conn.fetchval.assert_awaited_once()
    assert conn.fetchval.await_args.args[1:] == (OWNER_ID,)
    conn.execute.assert_awaited_once()
    assert conn.execute.await_args.args[1:] == (OWNER_ID, 7, CHAT_ID)
    assert ("не удалось привязать чат" in caplog.text) is link_fails
