"""Подстановка БД, репозиториев и настроек в хендлеры."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from app.db.repositories import Repositories
from app.services.moderation import ModerationService
from app.utils.settings import Settings


class ContextMiddleware(BaseMiddleware):
    def __init__(
        self,
        conn: aiosqlite.Connection,
        settings: Settings,
        moderation: ModerationService | None = None,
    ) -> None:
        self.conn = conn
        self.settings = settings
        self.repos = Repositories.from_connection(conn)
        self.moderation = moderation

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        data["db"] = self.conn
        data["repos"] = self.repos
        data["app_settings"] = self.settings
        data["moderation"] = self.moderation
        return await handler(event, data)
