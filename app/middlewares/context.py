"""Подстановка БД, репозиториев и настроек в хендлеры.

Есть два режима инъекции, и источник данных выбирается **один раз** при сборке
``Dispatcher`` (никакого переключения на первом сообщении):

* **SQLite (как раньше):** ``ContextMiddleware(conn, settings, moderation=None)``.
  Кладёт ``data["db"] = conn`` и ``data["repos"] = Repositories.from_connection(conn)``;
  сохраняет прежние ключи и добавляет ``data["portal_store"]`` на том же conn.
* **Store-контракт (новый явный путь):**
  ``ContextMiddleware(settings=settings, store=store, moderation=svc)``.
  ``store`` — уже готовый ``Store`` из ``app.db.contract.protocol``
  (SQLite- или PostgreSQL-бэкенд, middleware его не различает). Кладёт
  ``data["repos"] = store`` и **не** создаёт ``data["db"]``: у ``Store`` нет
  aiosqlite-соединения, а подсовывать его нельзя — иначе хендлеры молча читали
  бы другой бэкенд (тихий откат).
  Для роутера membership явно передаётся ``portal_store=bundle.portal``.

Инварианты (проверяются в конструкторе, а не на первом апдейте):

* ровно один из ``conn``/``store`` обязателен — иначе ``ValueError``;
* ``store`` обязан реализовывать фасеты ``Store`` (иначе ``TypeError``);
  сырое ``aiosqlite.Connection`` фасетов не имеет и тоже отвергается — так
  исключается имитация PG через SQLite.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from app.db.contract.protocol import PortalStore, Store
from app.db.repositories import Repositories
from app.db.sqlite_store import SqlitePortalStore
from app.services.moderation import ModerationService
from app.utils.settings import Settings

# Фасеты ``Store``: их наличие отличает хранилище от сырого соединения.
STORE_FACETS = (
    "chats",
    "filters",
    "whitelist",
    "warnings",
    "events",
    "settings",
    "pending_deletes",
    "seen_users",
    "punishments",
    "immunities",
    "staff",
)


class ContextMiddleware(BaseMiddleware):
    def __init__(
        self,
        conn: aiosqlite.Connection | None = None,
        settings: Settings | None = None,
        moderation: ModerationService | None = None,
        *,
        store: Store | None = None,
        portal_store: PortalStore | None = None,
    ) -> None:
        if settings is None:
            raise ValueError("ContextMiddleware: settings обязательны")
        if (conn is None) == (store is None):
            raise ValueError("ContextMiddleware: нужен ровно один источник данных — conn или store")
        if conn is not None and portal_store is not None:
            raise ValueError("ContextMiddleware: для conn portal_store создаётся автоматически")
        if store is not None:
            missing = [name for name in STORE_FACETS if not hasattr(store, name)]
            if missing:
                raise TypeError(
                    "ContextMiddleware: store не реализует фасеты Store: " + ", ".join(missing)
                )

        self.conn = conn
        self.store = store
        self.settings = settings
        self.moderation = moderation
        self.store_mode = store is not None
        if store is not None:
            self.repos: Repositories | Store = store
            self.portal_store = portal_store
        else:
            assert conn is not None  # гарантировано проверкой выше
            self.repos = Repositories.from_connection(conn)
            self.portal_store = SqlitePortalStore(conn)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not self.store_mode:
            data["db"] = self.conn
        if self.portal_store is not None:
            data["portal_store"] = self.portal_store
        data["repos"] = self.repos
        data["app_settings"] = self.settings
        data["moderation"] = self.moderation
        return await handler(event, data)
