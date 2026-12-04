"""Подстановка БД, репозиториев и настроек в хендлеры."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from app.db.repositories import Repositories
from app.utils.settings import Settings


class ContextMiddleware(BaseMiddleware):
    def __init__(self, conn: aiosqlite.Connection, settings: Settings) -> None:
        self.conn = conn
        self.settings = settings
        self.repos = Repositories.from_connection(conn)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        data["db"] = self.conn
        data["repos"] = self.repos
        data["app_settings"] = self.settings
        return await handler(event, data)
