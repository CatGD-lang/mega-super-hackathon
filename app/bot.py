"""Фабрика Bot и Dispatcher. Polling здесь не запускается."""

from __future__ import annotations

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.utils.settings import Settings


def create_bot(settings: Settings) -> Bot:
    """Создать Bot с HTML-разметкой по умолчанию."""
    return Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def create_dispatcher() -> Dispatcher:
    """Создать Dispatcher. Роутеры подключаются на этапе Telegram-слоя."""
    return Dispatcher()
