"""Сотрудники чата: роли moderator и auditor, хранящиеся в таблице ``staff``.

Администраторы Telegram в таблице не нужны: у них полный доступ всегда
(см. ``app.filters.roles.resolve_access``). Роль привязана к чату.
Модуль не знает про Telegram: только БД и соответствие роли уровню доступа.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import aiosqlite

from app.commands import Access

MODERATOR = "moderator"
AUDITOR = "auditor"
ROLES = (MODERATOR, AUDITOR)

# Роль -> уровень доступа. Auditor строго ниже MODERATOR: ручные санкции ему недоступны.
ROLE_ACCESS: dict[str, Access] = {
    MODERATOR: Access.MODERATOR,
    AUDITOR: Access.AUDITOR,
}

# Написания роли в команде /staffadd.
ROLE_ALIASES: dict[str, str] = {
    "moderator": MODERATOR,
    "mod": MODERATOR,
    "модератор": MODERATOR,
    "модер": MODERATOR,
    "auditor": AUDITOR,
    "aud": AUDITOR,
    "аудитор": AUDITOR,
}


def parse_role(word: str) -> str | None:
    """Роль по написанию (``moderator``, ``модератор``…); None — не роль."""
    return ROLE_ALIASES.get(word.strip().lower())


@dataclass(frozen=True, slots=True)
class StaffMember:
    chat_id: int
    user_id: int
    role: str
    added_by: int | None
    created_at: int


class StaffRepository:
    """Таблица ``staff`` на общем соединении."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get_role(self, chat_id: int, user_id: int) -> str | None:
        """Роль пользователя в чате — один запрос, по первичному ключу."""
        async with self.conn.execute(
            "SELECT role FROM staff WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return row["role"] if row else None

    async def set_role(
        self,
        chat_id: int,
        user_id: int,
        role: str,
        *,
        added_by: int | None = None,
        now: int | None = None,
    ) -> str:
        """Назначить роль; ``added`` / ``changed`` / ``same`` — что произошло."""
        if role not in ROLES:
            raise ValueError(f"неизвестная роль: {role}")
        previous = await self.get_role(chat_id, user_id)
        if previous == role:
            return "same"
        await self.conn.execute(
            """
            INSERT INTO staff(chat_id, user_id, role, added_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                role = excluded.role,
                added_by = excluded.added_by
            """,
            (chat_id, user_id, role, added_by, int(time.time()) if now is None else int(now)),
        )
        await self.conn.commit()
        return "added" if previous is None else "changed"

    async def remove(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM staff WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)

    async def list(self, chat_id: int) -> list[StaffMember]:
        async with self.conn.execute(
            """
            SELECT chat_id, user_id, role, added_by, created_at FROM staff
            WHERE chat_id = ? ORDER BY role, created_at, user_id
            """,
            (chat_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [StaffMember(**dict(row)) for row in rows]


async def staff_access(conn: aiosqlite.Connection | None, chat_id: int, user_id: int) -> Access:
    """Уровень по роли из БД (ALL, если роли нет); один запрос."""
    if conn is None:
        return Access.ALL
    role = await StaffRepository(conn).get_role(chat_id, user_id)
    return ROLE_ACCESS.get(role or "", Access.ALL)
