"""Жалобы участников (``/report``): защита от злоупотреблений и карточка для админов.

Жалоба ничего не наказывает. Она превращается в обычное событие ручной
проверки (``events``, ``verdict=review``) с теми же кнопками, что и у
спорных сообщений: решение принимает человек через ``resolve_review``.

Защита от злоупотреблений:

- кулдаун на автора: не чаще одной жалобы в ``REPORT_COOLDOWN`` секунд;
- дубль одной жалобы (чат + сообщение) схлопывается ``UNIQUE``;
- и то и другое решает один атомарный ``INSERT``, без гонки между апдейтами.

Проверки «нельзя жаловаться на админа / сотрудника / себя» — в хендлере:
им нужен Telegram. Модуль не ходит в сеть, исполнитель инъектируется.

Узкий ``ReportStore`` ниже — единственная поверхность хранилища жалоб. Эталон —
``ReportRepository`` (SQLite, ``aiosqlite``); PG-реализация —
:class:`app.db.pg.reports.PgReportStore` на существующей схеме ``reports``.
``submit_report`` принимает стор аргументом ``store=``; по умолчанию (как и в
хендлере) собирается SQLite-эталон на переданном ``conn``.
"""

from __future__ import annotations

import html
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import aiosqlite

from app.db.contract.models import Chat
from app.db.contract.protocol import ChatStore, EventStore, Store
from app.db.event_provenance import record_event
from app.db.repositories import Repositories
from app.keyboards import admin as review_keys
from app.services.actions import ActionExecutor, ActionKind, ModerationAction
from app.services.review import ReviewQueue
from app.texts import ru

REPORT_COOLDOWN = 60
REPORT_RULE_ID = "user_report"
REASON_MAX = 200
EXCERPT_MAX = 150

OK = "ok"
DUPLICATE = "duplicate"
COOLDOWN = "cooldown"


@dataclass(frozen=True, slots=True)
class ReportClaim:
    status: str
    report_id: int | None = None
    retry_after: int = 0


@dataclass(frozen=True, slots=True)
class ReportResult:
    status: str
    event_id: int | None = None
    retry_after: int = 0


@runtime_checkable
class ReportStore(Protocol):
    """Узкая поверхность хранилища жалоб (``reports``), общая для двух бэкендов.

    ``claim`` — атомарно занять жалобу с учётом кулдауна автора и дублей;
    ``attach_event`` / ``release`` — связать с событием проверки или откатить
    слот; ``count`` — счётчик жалоб чата. Реализации структурные: SQLite —
    :class:`ReportRepository`, PostgreSQL — ``PgReportStore``.
    """

    async def claim(
        self,
        chat_id: int,
        message_id: int,
        reporter_id: int,
        target_id: int,
        *,
        now: int,
        cooldown: int = REPORT_COOLDOWN,
    ) -> ReportClaim: ...

    async def attach_event(self, report_id: int, event_id: int) -> None: ...

    async def release(self, report_id: int) -> None: ...

    async def count(self, chat_id: int) -> int: ...


CreateReportEvent = Callable[[ChatStore, EventStore], Awaitable[tuple[Chat, int]]]


@runtime_checkable
class AtomicReportStore(ReportStore, Protocol):
    """Хранилище, которое возвращает результат только после коммита.

    ``create_event`` выполняет только операции БД через переданные фасеты.
    """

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
    ) -> tuple[ReportClaim, tuple[Chat, int] | None]: ...


class ReportRepository:
    """SQLite-реализация :class:`ReportStore` (таблица ``reports``)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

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
        """Занять жалобу: ``ok``, ``duplicate`` (уже есть) или ``cooldown`` (рано)."""
        async with self.conn.execute(
            """
            INSERT OR IGNORE INTO reports(chat_id, message_id, reporter_id, target_id, created_at)
            SELECT ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM reports
                WHERE chat_id = ? AND reporter_id = ? AND created_at > ?
            )
            """,
            (
                chat_id,
                message_id,
                reporter_id,
                target_id,
                now,
                chat_id,
                reporter_id,
                now - cooldown,
            ),
        ) as cur:
            inserted, report_id = cur.rowcount, cur.lastrowid
        await self.conn.commit()
        if inserted:
            return ReportClaim(OK, report_id)

        async with self.conn.execute(
            "SELECT 1 FROM reports WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ) as cur:
            if await cur.fetchone() is not None:
                return ReportClaim(DUPLICATE)
        async with self.conn.execute(
            "SELECT MAX(created_at) AS last FROM reports WHERE chat_id = ? AND reporter_id = ?",
            (chat_id, reporter_id),
        ) as cur:
            row = await cur.fetchone()
        last = int(row["last"]) if row and row["last"] is not None else now
        return ReportClaim(COOLDOWN, retry_after=max(1, cooldown - (now - last)))

    async def attach_event(self, report_id: int, event_id: int) -> None:
        await self.conn.execute(
            "UPDATE reports SET event_id = ? WHERE id = ?", (event_id, report_id)
        )
        await self.conn.commit()

    async def release(self, report_id: int) -> None:
        """Отозвать занятую жалобу, если карточку создать не удалось."""
        await self.conn.execute("DELETE FROM reports WHERE id = ?", (report_id,))
        await self.conn.commit()

    async def count(self, chat_id: int) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) AS n FROM reports WHERE chat_id = ?", (chat_id,)
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"])


def message_link(chat_id: int, message_id: int) -> str:
    """Ссылка на сообщение супергруппы; у обычных групп ссылок нет."""
    if chat_id > -(10**12):
        return ""
    return f"https://t.me/c/{-chat_id - 10**12}/{message_id}"


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def normalize_report_reason(text: str) -> str:
    return _clip(text, REASON_MAX)


def render_card(
    *,
    chat_id: int,
    message_id: int,
    reporter_id: int,
    target_id: int,
    event_id: int,
    reason: str,
    excerpt: str,
) -> str:
    link = message_link(chat_id, message_id)
    return ru.REPORT_CARD.format(
        event_id=event_id,
        chat_id=chat_id,
        message_id=message_id,
        link=ru.REPORT_LINK.format(url=link) if link else "",
        target_id=target_id,
        reporter_id=reporter_id,
        reason=html.escape(normalize_report_reason(reason)) or "—",
        excerpt=html.escape(_clip(excerpt, EXCERPT_MAX)) or "—",
    )


async def submit_report(
    repos: Repositories | Store,
    conn: aiosqlite.Connection | None,
    *,
    chat_id: int,
    chat_title: str | None,
    message_id: int,
    reporter_id: int,
    target_id: int,
    bot_id: int | None = None,
    reason: str = "",
    excerpt: str = "",
    executor: ActionExecutor | None = None,
    review: ReviewQueue | None = None,
    now: int | None = None,
    cooldown: int = REPORT_COOLDOWN,
    store: ReportStore | None = None,
) -> ReportResult:
    """Принять жалобу и отправить админам карточку проверки; никого не наказывает.

    ``store`` — бэкенд жалоб. По умолчанию (путь хендлера) — SQLite
    :class:`ReportRepository` поверх ``conn``; PG-вызывающий передаёт
    ``PgReportStore`` и оставляет ``conn=None``. На PG слот, событие и связь
    коммитятся вместе, а ошибка уведомления не отменяет принятую жалобу.
    ``bot_id`` — идентификатор доверенного бота, принявшего команду, для журнала.
    """
    moment = int(time.time()) if now is None else int(now)
    if store is None:
        if conn is None:
            raise TypeError("submit_report: нужен conn (SQLite) или store (PG)")
        store = ReportRepository(conn)

    async def create_event(chats: ChatStore, events: EventStore) -> tuple[Chat, int]:
        chat = await chats.get_or_create(chat_id, title=chat_title, now=moment)
        event_id = await record_event(
            events,
            chat_id,
            bot_id=bot_id,
            message_id=message_id,
            user_id=target_id,
            verdict="review",
            score=0,
            findings=[
                {
                    "rule_id": REPORT_RULE_ID,
                    "title": "Жалоба участника",
                    "category": "report",
                    "severity": "low",
                    "score": 0,
                }
            ],
            action="report",
            rule_id=REPORT_RULE_ID,
            now=moment,
        )
        return chat, event_id

    release_id = None
    try:
        if isinstance(store, AtomicReportStore):
            claim, saved = await store.claim_with_event(
                chat_id,
                message_id,
                reporter_id,
                target_id,
                now=moment,
                cooldown=cooldown,
                create_event=create_event,
            )
            if claim.status != OK:
                return ReportResult(claim.status, retry_after=claim.retry_after)
            assert saved is not None
            chat, event_id = saved
        else:
            claim = await store.claim(
                chat_id, message_id, reporter_id, target_id, now=moment, cooldown=cooldown
            )
            if claim.status != OK:
                return ReportResult(claim.status, retry_after=claim.retry_after)
            assert claim.report_id is not None
            release_id = claim.report_id
            chat, event_id = await create_event(repos.chats, repos.events)
            await store.attach_event(release_id, event_id)

        if review is not None:
            review.add(event_id, chat_id=chat_id, message_id=message_id, user_id=target_id)
        if executor is not None:
            await executor.execute(
                ModerationAction(
                    kind=ActionKind.NOTIFY_ADMINS,
                    chat_id=chat_id,
                    user_id=target_id,
                    message_id=message_id,
                    text=render_card(
                        chat_id=chat_id,
                        message_id=message_id,
                        reporter_id=reporter_id,
                        target_id=target_id,
                        event_id=event_id,
                        reason=reason,
                        excerpt=excerpt,
                    ),
                    log_channel_id=chat.log_channel_id,
                    keyboard=review_keys.review_keyboard(event_id),
                )
            )
    except Exception:
        # SQLite сохраняет прежнее поведение; на PG коммит уже необратим.
        if release_id is not None:
            await store.release(release_id)
        raise
    return ReportResult(OK, event_id=event_id)
