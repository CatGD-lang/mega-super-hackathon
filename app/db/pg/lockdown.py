"""PostgreSQL-бэкенд хранения режимов чата (``lockdowns``).

Реализует нейтральный порт ``app.services.lockdown.LockdownStore`` на
существующей схеме ``db/pg/schema.sql`` (таблица ``lockdowns``, PK
``(chat_id, kind)``, частичный индекс ``idx_lockdowns_until``). Поведение
обязано совпадать с SQLite-эталоном ``SqliteLockdownStore``: тот же DTO
``Lockdown``, ``put`` при повторе меняет только срок (``until``), сохраняя
прежние ``permissions_json``/``created_by``/``created_at``; ``add_kicked``
инкрементирует счётчик рейда; ``due`` отдаёт строки со ``until <= now``.

Ключевые отличия Postgres:

* ``permissions_json`` — колонка ``JSONB``; наружу отдаём текстом
  (``permissions_json::text AS permissions_json``), иначе сервис получил бы
  объект драйвера, а ``ChatPermissions.model_validate_json`` ждёт строку.
  ``jsonb`` нормализует форматирование (порядок ключей/пробелы), но JSON
  семантически равен исходному — на это и опирается паритет.
* ``add_kicked`` — один ``UPDATE ... RETURNING kicked``: параллельные кики не
  теряют инкремент (в отличие от SQLite-эталона «UPDATE затем SELECT»).
* Каждая операция берёт соединение из пула только на время запроса и сразу его
  отпускает: **транзакция не удерживается поверх сетевых вызовов Telegram**,
  сервис ходит в сеть между вызовами стора.

Модуль не импортирует ``app/db/pg/__init__.py`` и ``app/db/pg/store.py``:
``app/db/pg`` — namespace-package, бандл собирает оркестратор.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.services.lockdown import Lockdown

__all__ = ["PgLockdownStore"]

#: Колонки в порядке ``Lockdown``; ``permissions_json`` — текстом (см. выше).
_COLUMNS = (
    "chat_id, kind, until, permissions_json::text AS permissions_json, "
    "kicked, created_by, created_at"
)

#: ``put``: повторное включение меняет только срок, остальные поля сохраняются.
_UPSERT_SQL = """
INSERT INTO lockdowns(chat_id, kind, until, permissions_json, kicked,
                      created_by, created_at)
VALUES ($1, $2, $3, $4::jsonb, 0, $5, $6)
ON CONFLICT (chat_id, kind) DO UPDATE SET until = EXCLUDED.until
"""


def _row_to_lockdown(row: Any) -> Lockdown:
    """Строка ``lockdowns`` -> DTO ``Lockdown`` (типы приводим явно)."""
    return Lockdown(
        chat_id=int(row["chat_id"]),
        kind=str(row["kind"]),
        until=None if row["until"] is None else int(row["until"]),
        permissions_json=row["permissions_json"],
        kicked=int(row["kicked"]),
        created_by=None if row["created_by"] is None else int(row["created_by"]),
        created_at=int(row["created_at"]),
    )


class PgLockdownStore:
    """Порт ``LockdownStore`` поверх пула (или одного соединения) ``asyncpg``."""

    def __init__(self, pool: asyncpg.Pool | asyncpg.Connection) -> None:
        self.pool = pool

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """Соединение на время одного запроса; пул не создаёт и не закрывает."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    async def get(self, chat_id: int, kind: str) -> Lockdown | None:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM lockdowns WHERE chat_id = $1 AND kind = $2",
                int(chat_id),
                str(kind),
            )
        return _row_to_lockdown(row) if row is not None else None

    async def put(
        self,
        chat_id: int,
        kind: str,
        *,
        until: int | None,
        now: int,
        permissions_json: str | None = None,
        created_by: int | None = None,
    ) -> None:
        async with self._connection() as conn:
            await conn.execute(
                _UPSERT_SQL,
                int(chat_id),
                str(kind),
                None if until is None else int(until),
                permissions_json,
                None if created_by is None else int(created_by),
                int(now),
            )

    async def remove(self, chat_id: int, kind: str) -> bool:
        async with self._connection() as conn:
            removed = await conn.fetchval(
                "DELETE FROM lockdowns WHERE chat_id = $1 AND kind = $2 RETURNING 1",
                int(chat_id),
                str(kind),
            )
        return removed is not None

    async def extend(self, chat_id: int, kind: str, until: int) -> bool:
        async with self._connection() as conn:
            updated = await conn.fetchval(
                "UPDATE lockdowns SET until = $3 WHERE chat_id = $1 AND kind = $2 RETURNING 1",
                chat_id,
                kind,
                until,
            )
        return updated is not None

    async def remove_due(self, state: Lockdown, now: int) -> Lockdown | None:
        async with self._connection() as conn:
            row = await conn.fetchrow(
                f"DELETE FROM lockdowns WHERE chat_id = $1 AND kind = $2 "
                f"AND created_at = $3 AND until = $4 AND until <= $5 RETURNING {_COLUMNS}",
                state.chat_id,
                state.kind,
                state.created_at,
                state.until,
                now,
            )
        return _row_to_lockdown(row) if row is not None else None

    async def add_kicked(self, chat_id: int) -> int:
        async with self._connection() as conn:
            kicked = await conn.fetchval(
                "UPDATE lockdowns SET kicked = kicked + 1 "
                "WHERE chat_id = $1 AND kind = 'raid' "
                "RETURNING kicked",
                int(chat_id),
            )
        return int(kicked) if kicked is not None else 0

    async def due(self, now: int) -> list[Lockdown]:
        async with self._connection() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM lockdowns WHERE until IS NOT NULL AND until <= $1",
                int(now),
            )
        return [_row_to_lockdown(row) for row in rows]
