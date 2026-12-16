"""Сотрудники чата: роли moderator и auditor, хранящиеся в таблице ``staff``.

Администраторы Telegram в таблице не нужны: у них полный доступ всегда
(см. ``app.filters.roles.resolve_access``). Роль привязана к чату.
Модуль не знает про Telegram: только БД и соответствие роли уровню доступа.

Сервис не содержит SQL наружу: :class:`StaffRepository` — SQLite-эталон,
который структурно реализует узкий backend-neutral порт :class:`StaffStore`.
Поэтому существующие вызовы ``StaffRepository(conn)`` работают без изменений,
а PostgreSQL-реализация ``app.db.pg.staff.PgStaffStore`` инъектируется
напрямую как готовый порт (без SQLite-фасада).

Диспетчер использует фасет ``repos.staff`` на выбранном бэкенде. Прямые
вызовы проверок доступа по SQLite-соединению также поддерживаются.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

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


def timestamp(now: int | None = None) -> int:
    """Unix-секунды; ``now`` прокидывается явно, чтобы тесты морозили время."""
    return int(time.time()) if now is None else int(now)


@runtime_checkable
class StaffStore(Protocol):
    """Узкий порт хранения сотрудников: ровно то, что нужно обработчикам."""

    async def get_role(self, chat_id: int, user_id: int) -> str | None: ...

    async def set_role(
        self,
        chat_id: int,
        user_id: int,
        role: str,
        *,
        added_by: int | None = None,
        now: int | None = None,
    ) -> str: ...

    async def remove(self, chat_id: int, user_id: int) -> bool: ...

    async def list(self, chat_id: int) -> list[StaffMember]: ...


class StaffRepository:
    """SQLite-эталон порта: таблица ``staff`` на общем соединении.

    Структурно реализует :class:`StaffStore` (``get_role``/``set_role``/
    ``remove``/``list``), поэтому PG-реализацию можно инъектировать напрямую.
    Соединением владеет вызывающий, ``commit`` — здесь.
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get_role(self, chat_id: int, user_id: int) -> str | None:
        """Роль пользователя в чате — один запрос, по первичному ключу."""
        async with self.conn.execute(
            "SELECT role FROM staff WHERE platform = 'telegram' AND chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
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
            INSERT INTO staff(platform, chat_id, user_id, role, added_by, created_at)
            VALUES ('telegram', ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                role = excluded.role,
                added_by = excluded.added_by
            """,
            (int(chat_id), int(user_id), role, added_by, timestamp(now)),
        )
        await self.conn.commit()
        return "added" if previous is None else "changed"

    async def remove(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM staff WHERE platform = 'telegram' AND chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)

    async def list(self, chat_id: int) -> list[StaffMember]:
        async with self.conn.execute(
            """
            SELECT chat_id, user_id, role, added_by, created_at FROM staff
            WHERE platform = 'telegram' AND chat_id = ? ORDER BY role, created_at, user_id
            """,
            (int(chat_id),),
        ) as cur:
            rows = await cur.fetchall()
        return [StaffMember(**dict(row)) for row in rows]


def staff_for(repos: object | None, db: aiosqlite.Connection | None = None) -> StaffStore | None:
    """Взять готовый фасет, иначе адаптировать SQLite для старого вызова."""
    staff: StaffStore | None = getattr(repos, "staff", None)
    if staff is not None:
        return staff
    return StaffRepository(db) if db is not None else None


async def staff_access(
    source: StaffStore | aiosqlite.Connection | None,
    chat_id: int,
    user_id: int,
) -> Access:
    """Уровень по роли из БД (ALL, если роли нет); один запрос.

    ``source`` — готовый порт (например, ``PgStaffStore``) или SQLite-соединение,
    которое оборачивается в :class:`StaffRepository`.
    """
    if source is None:
        return Access.ALL
    store: StaffStore = source if isinstance(source, StaffStore) else StaffRepository(source)
    role = await store.get_role(chat_id, user_id)
    return ROLE_ACCESS.get(role or "", Access.ALL)


__all__ = [
    "AUDITOR",
    "MODERATOR",
    "ROLE_ACCESS",
    "ROLE_ALIASES",
    "ROLES",
    "StaffMember",
    "StaffRepository",
    "StaffStore",
    "parse_role",
    "staff_access",
    "staff_for",
    "timestamp",
]
