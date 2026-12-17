"""Telegram emits an account-link proof only for the owner of the bot DM."""

from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Update

from app.bot import create_dispatcher
from app.db.database import connect, init_db
from app.services import portal_identity
from app.utils.settings import Settings


def update(chat_id, chat_type):
    return Update.model_validate({
        "update_id": 17,
        "callback_query": {
            "id": "identity-test", "chat_instance": "fixture", "data": portal_identity.CALLBACK,
            "from": {"id": 71, "is_bot": False, "first_name": "Test"},
            "message": {"message_id": 1, "date": 1, "chat": {"id": chat_id, "type": chat_type}},
        },
    })


async def test_telegram_link_callback_stays_with_its_private_actor(tmp_path):
    path = tmp_path / "bot.db"
    conn = await connect(path)
    try:
        await init_db(conn)
        settings = Settings(bot_token="1:x", allowed_chat_ids=(), database_path=path)
        dispatcher = create_dispatcher(conn, settings)
        session = AsyncMock()
        bot = Bot(token="1:x", session=session)
        await dispatcher.feed_update(bot, update(-100, "supergroup"))
        await dispatcher.feed_update(bot, update(72, "private"))
        assert not await conn.execute_fetchall("SELECT digest FROM portal_identity_codes")
        session.reset_mock()

        await dispatcher.feed_update(bot, update(71, "private"))
        ack, sent = [call.args[1] for call in session.await_args_list]
        assert isinstance(ack, AnswerCallbackQuery) and isinstance(sent, SendMessage)
        assert sent.chat_id == 71
        code = sent.text.splitlines()[0].split(": ")[1]
        links = await conn.execute_fetchall(
            "SELECT platform, user_id, digest FROM portal_identity_codes",
        )
        assert list(map(tuple, links)) == [("telegram", 71, portal_identity._digest(code))]
        assert not await conn.execute_fetchall("SELECT code FROM portal_codes")
    finally:
        await conn.close()
