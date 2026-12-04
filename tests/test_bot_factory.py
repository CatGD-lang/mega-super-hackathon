"""Фабрики Bot и Dispatcher: создание без запуска polling."""

from __future__ import annotations

from aiogram import Bot, Dispatcher

from app.bot import create_bot, create_dispatcher
from app.utils.settings import Settings

FAKE_TOKEN = "123456789:" + "A" * 35


async def test_factories_create_objects_without_network() -> None:
    settings = Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=())
    bot = create_bot(settings)
    try:
        assert isinstance(bot, Bot)
        assert bot.token == FAKE_TOKEN
        assert isinstance(create_dispatcher(), Dispatcher)
    finally:
        await bot.session.close()
