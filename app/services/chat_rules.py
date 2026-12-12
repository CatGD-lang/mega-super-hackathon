"""Правила чата (``/rules``, ``/setrules``): один текст на чат в ``chat_rules``.

Публичный :class:`RulesRepository` — историческая SQLite-реализация узкого
backend-neutral порта :class:`RulesStore`. PostgreSQL-реализацию
(``app.db.pg.chat_rules.PgChatRulesStore``) инжектируют напрямую вместо неё:
оба класса структурно выполняют один и тот же протокол.
"""

from __future__ import annotations

import time
from typing import Protocol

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


class RulesRepository:
    """SQLite-реализация порта (legacy): соединением владеет вызывающий, commit — здесь."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int) -> str | None:
        async with self.conn.execute(
            "SELECT text FROM chat_rules WHERE chat_id = ?", (chat_id,)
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
            (chat_id, body, updated_by, timestamp(now)),
        )
        await self.conn.commit()

    async def clear(self, chat_id: int) -> bool:
        async with self.conn.execute("DELETE FROM chat_rules WHERE chat_id = ?", (chat_id,)) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


__all__ = [
    "CLEAR_WORDS",
    "RULES_MAX_LENGTH",
    "RulesRepository",
    "RulesStore",
    "normalize_text",
    "timestamp",
]
