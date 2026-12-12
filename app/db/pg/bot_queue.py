"""PostgreSQL-запросы бота для ``/queue``, ``/case`` и ``/export``.

Реализует узкий порт :class:`app.services.queue.QueueStore` поверх существующей
схемы ``db/pg/schema.sql``. Новых колонок и индексов нет — запросы опираются на
то, что уже есть:

* открытые случаи — частичный индекс ``idx_events_review_open``
  ``(chat_id, id DESC) WHERE verdict = 'review'``, порядок совпадает с
  ``ORDER BY id DESC``;
* экспорт за период — ``idx_events_chat_created`` ``(chat_id, created_at DESC)``
  (``id`` лишь добивает равные ``created_at``);
* карточка — поиск по ``id`` в партициях; команда не передаёт ``created_at``,
  поэтому для неоднозначного ID карточку не выдаём;
* история — ``idx_warnings_chat_user`` / ``idx_punishments_chat_user``;
* текст инцидента — PK ``incident_texts (event_id)``.

Смысл legacy-фильтров сохранён: открытые случаи — ``verdict = 'review'`` **без**
ручных решений ``manual:*``. В SQLite ``LIKE`` нечувствителен к регистру, поэтому
здесь стоит ``NOT ILIKE 'manual:%'``, а не ``LIKE`` (иначе ``MANUAL:ban`` попал бы
в очередь). Все запросы chat-scoped: пользовательская команда видит только свой
чат, а текст отдаётся лишь когда и событие, и строка текста принадлежат ему.
Исключение — определение исходного чата кнопки ручной проверки для проверки прав.

Владелец пула — оркестратор, поэтому ``close`` не нужен; для тестов и скриптов
допускается передать одиночное соединение ``asyncpg``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.db.contract.models import Event, PunishmentRecord, SeenUser, Warning, now_ts
from app.services.queue import (
    DAY,
    DEFAULT_RETENTION_DAYS,
    MAX_RETENTION_DAYS,
    RETENTION_SETTING,
)

__all__ = ["PgBotQueueStore"]

#: Row-конвенция SQLite: JSONB отдаём текстом под именем ``findings_json``.
EVENT_COLUMNS = """
    id, chat_id, message_id, user_id, verdict, score,
    findings::text AS findings_json, action, rule_id, created_at
"""

#: Открытые случаи: ``review`` без ручного решения. ``ILIKE`` — как SQLite LIKE.
OPEN_CASES_WHERE = "chat_id = $1 AND verdict = 'review' AND action NOT ILIKE 'manual:%'"

PUNISHMENT_COLUMNS = """
    id, chat_id, user_id, kind, until, source, moderator_id, reason,
    event_id, created_at, revoked_at
"""


def _event(record: Any) -> Event:
    return Event.from_row(dict(record))


class PgBotQueueStore:
    """``QueueStore`` поверх пула ``asyncpg`` (или одного соединения)."""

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

    async def count_open_cases(self, chat_id: int) -> int:
        async with self.connection() as conn:
            total = await conn.fetchval(
                f"SELECT count(*) FROM events WHERE {OPEN_CASES_WHERE}", int(chat_id)
            )
        return int(total or 0)

    async def open_cases(self, chat_id: int, *, limit: int, offset: int) -> list[Event]:
        async with self.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {EVENT_COLUMNS}
                FROM events
                WHERE {OPEN_CASES_WHERE}
                ORDER BY id DESC
                LIMIT $2 OFFSET $3
                """,
                int(chat_id),
                int(limit),
                int(offset),
            )
        return [_event(row) for row in rows]

    async def get_event(self, chat_id: int, event_id: int) -> Event | None:
        async with self.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {EVENT_COLUMNS}
                FROM events
                WHERE id = $1 AND chat_id = $2
                LIMIT 2
                """,
                int(event_id),
                int(chat_id),
            )
        return _event(rows[0]) if len(rows) == 1 else None

    async def get_review_chat(self, event_id: int) -> int | None:
        async with self.connection() as conn:
            rows = await conn.fetch("SELECT chat_id FROM events WHERE id = $1 LIMIT 2", event_id)
        return int(rows[0]["chat_id"]) if len(rows) == 1 else None

    async def get_incident_text(
        self, chat_id: int, event_id: int, *, now: int | None = None
    ) -> str | None:
        """Текст события этого чата в пределах срока хранения.

        Join по ``events`` не даёт отдать чужой текст по одному ``event_id``:
        нужны и событие, и строка текста с тем же ``chat_id``. Просроченный текст
        не возвращается (в отличие от SQLite, здесь порт только читает).
        """
        timestamp = now_ts(now)
        async with self.connection() as conn:
            border = timestamp - await self._retention(conn)
            row = await conn.fetchrow(
                """
                SELECT t.text
                FROM incident_texts t
                JOIN events e ON e.id = t.event_id AND e.chat_id = t.chat_id
                WHERE t.event_id = $1 AND t.chat_id = $2 AND t.created_at >= $3
                LIMIT 1
                """,
                int(event_id),
                int(chat_id),
                border,
            )
        return None if row is None else str(row["text"])

    @staticmethod
    async def _retention(conn: Any) -> int:
        """Срок хранения текста в секундах — как ``IncidentTextStore.retention``."""
        value = await conn.fetchval("SELECT value FROM settings WHERE key = $1", RETENTION_SETTING)
        try:
            days = int(value) if value is not None else DEFAULT_RETENTION_DAYS
        except (TypeError, ValueError):
            days = DEFAULT_RETENTION_DAYS
        return max(1, min(days, MAX_RETENTION_DAYS)) * DAY

    async def get_author(self, chat_id: int, user_id: int) -> SeenUser | None:
        async with self.connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT chat_id, user_id, username, full_name,
                       first_seen, last_seen, joined_at
                FROM seen_users
                WHERE chat_id = $1 AND user_id = $2
                """,
                int(chat_id),
                int(user_id),
            )
        return None if row is None else SeenUser.from_row(dict(row))

    async def list_punishments(
        self, chat_id: int, user_id: int, *, limit: int
    ) -> list[PunishmentRecord]:
        async with self.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {PUNISHMENT_COLUMNS}
                FROM punishments
                WHERE chat_id = $1 AND user_id = $2
                ORDER BY created_at DESC, id DESC
                LIMIT $3
                """,
                int(chat_id),
                int(user_id),
                int(limit),
            )
        return [PunishmentRecord.from_row(dict(row)) for row in rows]

    async def list_warnings(self, chat_id: int, user_id: int, *, limit: int) -> list[Warning]:
        async with self.connection() as conn:
            rows = await conn.fetch(
                """
                SELECT id, chat_id, user_id, moderator_id, rule_id, reason,
                       created_at, expires_at, revoked_at
                FROM warnings
                WHERE chat_id = $1 AND user_id = $2
                ORDER BY created_at DESC, id DESC
                LIMIT $3
                """,
                int(chat_id),
                int(user_id),
                int(limit),
            )
        return [Warning.from_row(dict(row)) for row in rows]

    async def export_events(self, chat_id: int, *, since: int, limit: int) -> list[Event]:
        async with self.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {EVENT_COLUMNS}
                FROM events
                WHERE chat_id = $1 AND created_at >= $2
                ORDER BY created_at DESC, id DESC
                LIMIT $3
                """,
                int(chat_id),
                int(since),
                int(limit),
            )
        return [_event(row) for row in rows]
