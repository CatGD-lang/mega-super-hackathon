"""Правила чата (``/rules``, ``/setrules``): один текст на чат в таблице ``chat_rules``."""

from __future__ import annotations

import time

import aiosqlite

# Лимит с запасом до 4096 символов сообщения Telegram: к тексту добавляется заголовок.
RULES_MAX_LENGTH = 2000
CLEAR_WORDS = frozenset({"off", "clear", "выкл", "сброс"})


class RulesRepository:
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
        text = text.strip()
        if not text:
            raise ValueError("текст правил пуст: для очистки используй clear()")
        if len(text) > RULES_MAX_LENGTH:
            raise ValueError(f"правила длиннее {RULES_MAX_LENGTH} символов")
        await self.conn.execute(
            """
            INSERT INTO chat_rules(chat_id, text, updated_by, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                text = excluded.text,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (chat_id, text, updated_by, int(time.time()) if now is None else int(now)),
        )
        await self.conn.commit()

    async def clear(self, chat_id: int) -> bool:
        async with self.conn.execute("DELETE FROM chat_rules WHERE chat_id = ?", (chat_id,)) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)
