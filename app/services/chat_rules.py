"""Правила чата (``/rules``, ``/setrules``): один текст на чат в ``chat_rules``.

Сервис не содержит SQL: публичный :class:`RulesRepository` — тонкая обёртка над
узким backend-neutral портом :class:`RulesStore`. Переданное соединение
``aiosqlite`` по умолчанию оборачивается в :class:`SqliteRulesStore`, поэтому
существующие вызовы ``RulesRepository(db)`` работают без изменений; реализацию
PostgreSQL даёт ``app.db.pg.chat_rules.PgChatRulesStore``.
"""

from __future__ import annotations

import time
from typing import Protocol, runtime_checkable

import aiosqlite

# Лимит с запасом до 4096 символов сообщения Telegram: к тексту добавляется заголовок.
RULES_MAX_LENGTH = 2000
CLEAR_WORDS = frozenset({"off", "clear", "выкл", "сброс"})


def normalize_text(text: str) -> str:
    """Обрезать и проверить текст правил; общая валидация обоих бэкендов."""
    body = text.strip()
    if not body:
        raise ValueError("текст правил пуст: для очистки используй clear()")
    if len(body) > RULES_MAX_LENGTH:
        raise ValueError(f"правила длиннее {RULES_MAX_LENGTH} символов")
    return body


def timestamp(now: int | None = None) -> int:
    """Unix-секунды; ``now`` прокидывается явно, чтобы тесты морозили время."""
    return int(time.time()) if now is None else int(now)


@runtime_checkable
class RulesStore(Protocol):
    """Узкий порт хранения правил: ровно то, что нужно обработчикам."""

    async def get(self, chat_id: int) -> str | None: ...

    async def set(
        self,
        chat_id: int,
        text: str,
        *,
        updated_by: int | None = None,
        now: int | None = None,
    ) -> None: ...

    async def clear(self, chat_id: int) -> bool: ...


class SqliteRulesStore:
    """SQLite-реализация порта: соединением владеет вызывающий, commit — здесь."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int) -> str | None:
        async with self.conn.execute(
            "SELECT text FROM chat_rules WHERE chat_id = ?", (int(chat_id),)
        ) as cur:
            row = await cur.fetchone()
        return row["text"] if row else None

    async def set(
        self,
        chat_id: int,
        text: str,
        *,
        updated_by: int | None = None,
        now: int | None = None,
    ) -> None:
        body = normalize_text(text)
        await self.conn.execute(
            """
            INSERT INTO chat_rules(chat_id, text, updated_by, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                text = excluded.text,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (int(chat_id), body, updated_by, timestamp(now)),
        )
        await self.conn.commit()

    async def clear(self, chat_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM chat_rules WHERE chat_id = ?", (int(chat_id),)
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


def _as_store(source: RulesStore | aiosqlite.Connection) -> RulesStore:
    """Соединение -> SQLite-порт; готовый порт (например, PG) — как есть."""
    if isinstance(source, RulesStore):
        return source
    return SqliteRulesStore(source)


class RulesRepository:
    """Обратная совместимость публичных вызовов: ``get``/``set``/``clear``."""

    def __init__(self, db: RulesStore | aiosqlite.Connection) -> None:
        self.store = _as_store(db)

    async def get(self, chat_id: int) -> str | None:
        return await self.store.get(chat_id)

    async def set(
        self,
        chat_id: int,
        text: str,
        *,
        updated_by: int | None = None,
        now: int | None = None,
    ) -> None:
        await self.store.set(chat_id, text, updated_by=updated_by, now=now)

    async def clear(self, chat_id: int) -> bool:
        return await self.store.clear(chat_id)


__all__ = [
    "CLEAR_WORDS",
    "RULES_MAX_LENGTH",
    "RulesRepository",
    "RulesStore",
    "SqliteRulesStore",
    "normalize_text",
    "timestamp",
]
