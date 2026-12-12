"""PostgreSQL-хранилище сотрудников чата (``staff``).

Поведение совпадает с SQLite-эталоном ``app.services.staff``: те же роли
(``moderator``/``auditor``), та же валидация (:data:`ROLES`), тот же явно
переданный ``now`` (unix-секунды) и те же результаты ``get_role`` /
``set_role`` / ``remove`` / ``list``. Схема — существующая таблица ``staff`` из
``db/pg/schema.sql`` (новых колонок не добавляем).

Атомарность (главное отличие от SQLite-эталона, который делает
read-modify-write двумя шагами):

* ``set_role`` целиком идёт в одной транзакции и сначала берёт блокировку
  существующего ряда (``SELECT ... FOR UPDATE``): тогда конкурентный
  ``remove`` не может удалить ряд между чтением и ``UPDATE``. Если ряда нет —
  ``INSERT ... ON CONFLICT DO NOTHING RETURNING 1`` даёт ``added``, а гонку
  «ряд вставили между SELECT и INSERT» ловит повтор цикла под read_committed.
  Равная роль — ``same`` без записи; иначе ``UPDATE`` — ``changed``. Значит
  ``created_at`` у существующего ряда не меняется (как в SQLite), а два
  назначения не дают двух ``added``;
* ``remove`` — один ``DELETE ... RETURNING 1``, то есть ``True`` вернётся ровно
  один раз.

Владелец пула — оркестратор, поэтому ``close`` не нужен; для тестов и скриптов
допускается передать одиночное соединение ``asyncpg``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.db.contract.errors import Unavailable
from app.services.staff import ROLES, StaffMember, timestamp

__all__ = ["PgStaffStore"]

STAFF_COLUMNS = "chat_id, user_id, role, added_by, created_at"


def _member(record: asyncpg.Record | None) -> StaffMember | None:
    """``asyncpg.Record`` -> :class:`StaffMember` (``None`` остаётся ``None``)."""
    if record is None:
        return None
    added_by = record["added_by"]
    return StaffMember(
        chat_id=int(record["chat_id"]),
        user_id=int(record["user_id"]),
        role=str(record["role"]),
        added_by=None if added_by is None else int(added_by),
        created_at=int(record["created_at"]),
    )


class PgStaffStore:
    """``StaffStore`` поверх пула ``asyncpg`` (или одного соединения)."""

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

    async def get_role(self, chat_id: int, user_id: int) -> str | None:
        try:
            async with self.connection() as conn:
                role = await conn.fetchval(
                    "SELECT role FROM staff WHERE chat_id = $1 AND user_id = $2",
                    int(chat_id),
                    int(user_id),
                )
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            raise Unavailable("не удалось прочитать роль сотрудника") from exc
        return None if role is None else str(role)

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
        target_chat = int(chat_id)
        target_user = int(user_id)
        stamp = timestamp(now)
        async with self.connection() as conn, conn.transaction():
            # Сначала блокируем существующий ряд: тогда конкурентный remove не
            # сможет удалить его между чтением и UPDATE. Если ряда нет — вставляем
            # атомарно; гонку «вставили между SELECT и INSERT» ловим повтором под
            # read_committed (conflict -> повторный SELECT уже видит чужой ряд).
            while True:
                previous = await conn.fetchval(
                    """
                    SELECT role FROM staff
                    WHERE chat_id = $1 AND user_id = $2
                    FOR UPDATE
                    """,
                    target_chat,
                    target_user,
                )
                if previous is not None:
                    if previous == role:
                        return "same"
                    await conn.execute(
                        """
                        UPDATE staff SET role = $3, added_by = $4
                        WHERE chat_id = $1 AND user_id = $2
                        """,
                        target_chat,
                        target_user,
                        role,
                        added_by,
                    )
                    return "changed"
                created = await conn.fetchval(
                    """
                    INSERT INTO staff(chat_id, user_id, role, added_by, created_at)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (chat_id, user_id) DO NOTHING
                    RETURNING 1
                    """,
                    target_chat,
                    target_user,
                    role,
                    added_by,
                    stamp,
                )
                if created is not None:
                    return "added"
                # Ряд вставили конкурентно — читаем его роль на следующей итерации.

    async def remove(self, chat_id: int, user_id: int) -> bool:
        """Удалить роль; ``True`` — если ряд реально был удалён (один запрос)."""
        async with self.connection() as conn:
            deleted = await conn.fetchval(
                """
                DELETE FROM staff WHERE chat_id = $1 AND user_id = $2
                RETURNING 1
                """,
                int(chat_id),
                int(user_id),
            )
        return deleted is not None

    async def list(self, chat_id: int) -> list[StaffMember]:
        async with self.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {STAFF_COLUMNS} FROM staff
                WHERE chat_id = $1 ORDER BY role, created_at, user_id
                """,
                int(chat_id),
            )
        return [member for member in (_member(row) for row in rows) if member is not None]
