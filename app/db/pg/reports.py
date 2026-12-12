"""PostgreSQL-реализация узкого ``ReportStore`` (таблица ``reports``).

Эталон поведения — ``app.services.reports.ReportRepository`` (SQLite): те же
статусы ``ok`` / ``duplicate`` / ``cooldown``, тот же ``retry_after`` и тот же
порядок разбора «почему не вставилось» (сначала дубль, потом кулдаун).

Почему не хватает одного ``INSERT ... WHERE NOT EXISTS``. На PostgreSQL под
READ COMMITTED два одновременных ``claim`` одного автора с разными
``message_id`` берут снимок до коммита соседа, оба проходят проверку кулдауна и
оба вставляют строку — ``UNIQUE (chat_id, message_id)`` их не ловит, потому что
сообщения разные. Поэтому ``claim`` целиком идёт в транзакции и первым делом
берёт транзакционный advisory-замок на ``(chat_id, reporter_id)``: второй
претендент ждёт коммита первого, а следующий оператор READ COMMITTED уже видит
его строку. Уникальность одного ``message_id`` остаётся за схемой
(``reports_unique``) и гасится ``ON CONFLICT DO NOTHING``.

``claim_with_event`` держит тот же замок до коммита жалобы, события и их связи.
Сетевых вызовов (Telegram и прочее) внутри транзакции нет: уведомление админов
идёт в ``submit_report`` после коммита.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.db.contract.models import Chat
from app.db.pg.moderation import PgStore
from app.services.reports import (
    COOLDOWN,
    DUPLICATE,
    OK,
    REPORT_COOLDOWN,
    CreateReportEvent,
    ReportClaim,
)

__all__ = ["PgReportStore"]

#: Свой префикс advisory-замка, чтобы не пересечься с замками портала.
_REPORT_LOCK_NAMESPACE = "shield:reports:"


class PgReportStore:
    """``ReportStore`` поверх пула ``asyncpg`` (или одного соединения).

    Конструктор принимает пул или готовое соединение — так же, как ``PgStore``.
    Владелец пула — оркестратор; стор его не закрывает.
    """

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """Соединение из пула на время вызова (или переданное напрямую)."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    async def claim(
        self,
        chat_id: int,
        message_id: int,
        reporter_id: int,
        target_id: int,
        *,
        now: int,
        cooldown: int = REPORT_COOLDOWN,
    ) -> ReportClaim:
        """Занять жалобу: ``ok``, ``duplicate`` (уже есть) или ``cooldown`` (рано).

        Замок на ``(chat_id, reporter_id)`` сериализует претендентов одного автора
        и держится до конца транзакции; ``UNIQUE`` по ``(chat_id, message_id)``
        отсекает повтор того же сообщения другим автором.
        """
        async with self._connection() as conn, conn.transaction():
            return await self._claim(
                conn, chat_id, message_id, reporter_id, target_id, now=now, cooldown=cooldown
            )

    async def _claim(
        self,
        conn: Any,
        chat_id: int,
        message_id: int,
        reporter_id: int,
        target_id: int,
        *,
        now: int,
        cooldown: int,
    ) -> ReportClaim:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended("
            "$1 || $2::bigint::text || ':' || $3::bigint::text, 0))",
            _REPORT_LOCK_NAMESPACE,
            chat_id,
            reporter_id,
        )
        inserted = await conn.fetchval(
            """
            INSERT INTO reports(chat_id, message_id, reporter_id, target_id, created_at)
            SELECT $1, $2, $3, $4, $5
            WHERE NOT EXISTS (
                SELECT 1 FROM reports
                WHERE chat_id = $1 AND reporter_id = $3 AND created_at > $6
            )
            ON CONFLICT (chat_id, message_id) DO NOTHING
            RETURNING id
            """,
            chat_id,
            message_id,
            reporter_id,
            target_id,
            now,
            now - cooldown,
        )
        if inserted is not None:
            return ReportClaim(OK, int(inserted))

        # Порядок разбора как в SQLite: дубль важнее кулдауна.
        duplicate = await conn.fetchval(
            "SELECT 1 FROM reports WHERE chat_id = $1 AND message_id = $2",
            chat_id,
            message_id,
        )
        if duplicate is not None:
            return ReportClaim(DUPLICATE)
        last = await conn.fetchval(
            "SELECT MAX(created_at) FROM reports WHERE chat_id = $1 AND reporter_id = $2",
            chat_id,
            reporter_id,
        )
        base = int(last) if last is not None else now
        return ReportClaim(COOLDOWN, retry_after=max(1, cooldown - (now - base)))

    async def claim_with_event(
        self,
        chat_id: int,
        message_id: int,
        reporter_id: int,
        target_id: int,
        *,
        now: int,
        cooldown: int,
        create_event: CreateReportEvent,
    ) -> tuple[ReportClaim, tuple[Chat, int] | None]:
        async with self._connection() as conn:
            if conn.is_in_transaction():
                # Savepoint не гарантирует коммит перед уведомлением.
                raise RuntimeError("для атомарной жалобы нужно соединение вне транзакции")
            async with conn.transaction(isolation="read_committed"):
                claim = await self._claim(
                    conn, chat_id, message_id, reporter_id, target_id, now=now, cooldown=cooldown
                )
                if claim.status != OK:
                    return claim, None
                assert claim.report_id is not None
                repos = PgStore(conn)
                chat, event_id = await create_event(repos.chats, repos.events)
                if await self._attach_event(conn, claim.report_id, event_id) != "UPDATE 1":
                    raise RuntimeError("не удалось связать жалобу с событием")
                return claim, (chat, event_id)

    @staticmethod
    async def _attach_event(conn: Any, report_id: int, event_id: int) -> str:
        return await conn.execute(
            "UPDATE reports SET event_id = $1 WHERE id = $2", event_id, report_id
        )

    async def attach_event(self, report_id: int, event_id: int) -> None:
        """Связать занятую жалобу с событием ручной проверки."""
        async with self._connection() as conn:
            await self._attach_event(conn, report_id, event_id)

    async def release(self, report_id: int) -> None:
        """Отозвать занятую жалобу, если карточку создать не удалось."""
        async with self._connection() as conn:
            await conn.execute("DELETE FROM reports WHERE id = $1", report_id)

    async def count(self, chat_id: int) -> int:
        async with self._connection() as conn:
            total = await conn.fetchval("SELECT COUNT(*) FROM reports WHERE chat_id = $1", chat_id)
        return int(total or 0)
