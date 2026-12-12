"""PostgreSQL-хранилище правил чата (``chat_rules``).

Поведение совпадает с SQLite-эталоном ``app.services.chat_rules.RulesRepository``:
та же валидация текста (:func:`normalize_text`), тот же явно переданный ``now``
(unix-секунды), те же результаты ``get``/``set``/``clear``. Схема — существующая
таблица ``chat_rules`` из ``db/pg/schema.sql`` (новых колонок не добавляем).

Владелец пула — оркестратор, поэтому ``close`` не нужен; для тестов и скриптов
допускается передать одиночное соединение ``asyncpg``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.services.chat_rules import normalize_text, timestamp

__all__ = ["PgChatRulesStore"]


class PgChatRulesStore:
    """``RulesStore`` поверх пула ``asyncpg`` (или одного соединения)."""

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        """Соединение из пула на время запроса (или переданное напрямую)."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    async def get(self, chat_id: int) -> str | None:
        async with self.connection() as conn:
            text = await conn.fetchval(
                "SELECT text FROM chat_rules WHERE chat_id = $1", int(chat_id)
            )
        return None if text is None else str(text)

    async def set(
        self,
        chat_id: int,
        text: str,
        *,
        updated_by: int | None = None,
        now: int | None = None,
    ) -> None:
        body = normalize_text(text)
        async with self.connection() as conn:
            await conn.execute(
                """
                INSERT INTO chat_rules(chat_id, text, updated_by, updated_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (chat_id) DO UPDATE SET
                    text = excluded.text,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                int(chat_id),
                body,
                updated_by,
                timestamp(now),
            )

    async def clear(self, chat_id: int) -> bool:
        async with self.connection() as conn:
            deleted = await conn.fetchval(
                "DELETE FROM chat_rules WHERE chat_id = $1 RETURNING 1", int(chat_id)
            )
        return deleted is not None
