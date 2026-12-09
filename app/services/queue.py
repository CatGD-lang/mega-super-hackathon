"""Очередь проверки, карточка случая, экспорт журнала и тексты инцидентов.

- ``IncidentTextStore`` — тексты только флаговых инцидентов (review/block со
  сработавшими правилами), обрезанные до ``TEXT_LIMIT``. Срок хранения —
  ключ ``incident_text_retention_days`` таблицы ``settings`` (по умолчанию
  30 дней); просроченное удаляется при каждом обращении. Чистые сообщения
  не хранятся никогда.
- ``QueueService`` — открытые случаи (``verdict='review'`` без решения
  ``manual:*``), карточка ``/case`` и строки экспорта ``/export``.

Сервис не зависит от Telegram: хендлеры только проверяют права и отвечают.
"""

from __future__ import annotations

import csv
import html
import io
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import aiosqlite

from app.analysis.base import Verdict, VerdictAction
from app.db.repositories import Event, PunishmentRecord, Repositories, SeenUser, Warning
from app.texts import queue as tx
from app.utils.duration import DurationError, parse_duration

logger = logging.getLogger(__name__)

DAY = 86400
TEXT_LIMIT = 2000
RETENTION_SETTING = "incident_text_retention_days"
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 365
PAGE_SIZE = 10
EXPORT_DEFAULT = 7 * DAY
EXPORT_MAX_DAYS = 90
EXPORT_MAX = EXPORT_MAX_DAYS * DAY
EXPORT_ROW_LIMIT = 5000
HISTORY_LIMIT = 10


def should_store_text(verdict: Verdict) -> bool:
    """Текст храним только у флаговых инцидентов: review/block со сработавшими правилами.

    Чистое сообщение (без находок) не хранится, даже если политика первого
    сообщения отправила его на проверку. Самоповреждение (``no_punish``) —
    тоже нет: это чувствительные данные, админы и так получают уведомление.
    """
    if verdict.action not in (VerdictAction.REVIEW, VerdictAction.BLOCK):
        return False
    return verdict.triggered and not verdict.no_punish


class IncidentTextStore:
    """Тексты флаговых инцидентов с ограниченным сроком хранения."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        retention_days: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = conn
        self.retention_days = retention_days
        self.clock = clock

    def _now(self, now: int | None) -> int:
        return int(self.clock()) if now is None else now

    async def retention(self) -> int:
        """Срок хранения в секундах: явный параметр, иначе настройка, иначе 30 дней."""
        days = self.retention_days
        if days is None:
            async with self.conn.execute(
                "SELECT value FROM settings WHERE key = ?", (RETENTION_SETTING,)
            ) as cur:
                row = await cur.fetchone()
            try:
                days = int(row[0]) if row else DEFAULT_RETENTION_DAYS
            except (TypeError, ValueError):
                days = DEFAULT_RETENTION_DAYS
        return max(1, min(int(days), MAX_RETENTION_DAYS)) * DAY

    async def purge(self, *, now: int | None = None) -> int:
        """Удалить тексты старше срока хранения; сколько удалено."""
        border = self._now(now) - await self.retention()
        async with self.conn.execute(
            "DELETE FROM incident_texts WHERE created_at < ?", (border,)
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return int(deleted)

    async def save(self, event_id: int, chat_id: int, text: str, *, now: int | None = None) -> bool:
        """Сохранить текст события (обрезанный до ``TEXT_LIMIT``); пустой не храним."""
        body = (text or "").strip()
        if not body:
            return False
        timestamp = self._now(now)
        await self.purge(now=timestamp)
        await self.conn.execute(
            """
            INSERT INTO incident_texts(event_id, chat_id, text, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                text = excluded.text, created_at = excluded.created_at
            """,
            (event_id, chat_id, body[:TEXT_LIMIT], timestamp),
        )
        await self.conn.commit()
        return True

    async def get(self, event_id: int, *, now: int | None = None) -> str | None:
        """Текст события, если ещё хранится (просроченные сначала удаляются)."""
        await self.purge(now=now)
        async with self.conn.execute(
            "SELECT text FROM incident_texts WHERE event_id = ?", (event_id,)
        ) as cur:
            row = await cur.fetchone()
        return str(row[0]) if row else None


async def record_incident_text(
    repos: Any,
    event_id: int,
    chat_id: int,
    text: str,
    verdict: Verdict,
    *,
    now: int | None = None,
) -> bool:
    """Хук конвейера: сохранить текст флагового инцидента.

    Никогда не роняет модерацию: нет соединения или таблицы — просто False.
    """
    if not should_store_text(verdict):
        return False
    conn = getattr(getattr(repos, "events", None), "conn", None)
    if conn is None:
        return False
    try:
        return await IncidentTextStore(conn).save(event_id, chat_id, text, now=now)
    except (sqlite3.Error, ValueError):
        logger.exception("не удалось сохранить текст инцидента %s", event_id)
        return False


# --- очередь и карточка -------------------------------------------------------


def case_status(event: Event) -> str:
    """Статус решения по событию для карточки и экспорта."""
    if event.action.startswith("manual:"):
        return tx.STATUS_MANUAL.format(action=event.action.removeprefix("manual:"))
    if event.verdict == "review":
        return tx.STATUS_OPEN
    return tx.STATUS_AUTO


def event_category(event: Event) -> str:
    """Категория главной находки (с наибольшим баллом); пусто, если находок нет."""
    if not event.findings:
        return ""
    top = max(event.findings, key=lambda item: (item.get("score", 0), item.get("rule_id", "")))
    return str(top.get("category", ""))


def event_rules(event: Event) -> str:
    rules = [str(item.get("rule_id", "")) for item in event.findings if item.get("rule_id")]
    return ", ".join(rules) or "нет"


def format_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M")


def author_label(user_id: int | None, seen: SeenUser | None = None) -> str:
    """Автор для HTML: @ник или имя с id; уже экранирован."""
    if user_id is None:
        return tx.CASE_NO_AUTHOR
    if seen is not None and seen.username:
        return html.escape(f"@{seen.username} ({user_id})")
    if seen is not None and seen.full_name:
        return html.escape(f"{seen.full_name} ({user_id})")
    return str(user_id)


@dataclass(frozen=True, slots=True)
class QueuePage:
    events: tuple[Event, ...]
    total: int
    page: int
    pages: int


@dataclass(frozen=True, slots=True)
class CaseCard:
    event: Event
    author: SeenUser | None = None
    text: str | None = None
    punishments: tuple[PunishmentRecord, ...] = ()
    warnings: tuple[Warning, ...] = ()
    status: str = ""


@dataclass(frozen=True, slots=True)
class ExportResult:
    rows: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    truncated: bool = False


class QueueService:
    """Очередь проверки, карточки случаев и экспорт журнала одного чата."""

    def __init__(
        self,
        repos: Repositories,
        *,
        texts: IncidentTextStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.repos = repos
        self.conn: aiosqlite.Connection = repos.events.conn
        self.clock = clock
        self.texts = texts if texts is not None else IncidentTextStore(self.conn, clock=clock)

    async def open_cases(self, chat_id: int, *, page: int = 1) -> QueuePage:
        """Открытые случаи ручной проверки, новые сверху, по ``PAGE_SIZE``."""
        where = "chat_id = ? AND verdict = 'review' AND action NOT LIKE 'manual:%'"
        async with self.conn.execute(
            f"SELECT COUNT(*) FROM events WHERE {where}", (chat_id,)
        ) as cur:
            row = await cur.fetchone()
        total = int(row[0]) if row else 0
        pages = max(1, -(-total // PAGE_SIZE))
        page = max(1, min(page, pages))
        async with self.conn.execute(
            f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (chat_id, PAGE_SIZE, (page - 1) * PAGE_SIZE),
        ) as cur:
            rows = await cur.fetchall()
        events = tuple(Event.from_row(item) for item in rows)
        return QueuePage(events=events, total=total, page=page, pages=pages)

    async def case(self, chat_id: int, event_id: int) -> CaseCard | None:
        """Карточка события этого чата; None — нет такого или оно из другого чата."""
        event = await self.repos.events.get(event_id)
        if event is None or event.chat_id != chat_id:
            return None
        text = await self.texts.get(event_id, now=int(self.clock()))
        author = None
        punishments: tuple[PunishmentRecord, ...] = ()
        warnings: tuple[Warning, ...] = ()
        if event.user_id is not None:
            author = await self.repos.seen_users.get(chat_id, event.user_id)
            punishments = tuple(
                await self.repos.punishments.list_for_user(
                    chat_id, event.user_id, limit=HISTORY_LIMIT
                )
            )
            async with self.conn.execute(
                """
                SELECT * FROM warnings WHERE chat_id = ? AND user_id = ?
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (chat_id, event.user_id, HISTORY_LIMIT),
            ) as cur:
                warnings = tuple(Warning.from_row(item) for item in await cur.fetchall())
        return CaseCard(
            event=event,
            author=author,
            text=text,
            punishments=punishments,
            warnings=warnings,
            status=case_status(event),
        )

    async def export(self, chat_id: int, *, period: int) -> ExportResult:
        """Строки CSV за период (старые сверху), не больше ``EXPORT_ROW_LIMIT``."""
        since = int(self.clock()) - period
        async with self.conn.execute(
            """
            SELECT * FROM events WHERE chat_id = ? AND created_at >= ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (chat_id, since, EXPORT_ROW_LIMIT + 1),
        ) as cur:
            rows = await cur.fetchall()
        truncated = len(rows) > EXPORT_ROW_LIMIT
        events = [Event.from_row(item) for item in rows[:EXPORT_ROW_LIMIT]]
        events.reverse()
        return ExportResult(rows=tuple(export_row(event) for event in events), truncated=truncated)


# --- рендер ---------------------------------------------------------------------


def render_queue(page: QueuePage) -> str:
    if page.total == 0:
        return tx.QUEUE_EMPTY
    lines = [tx.QUEUE_TITLE.format(total=page.total, page=page.page, pages=page.pages)]
    for event in page.events:
        lines.append(
            tx.QUEUE_LINE.format(
                id=event.id,
                when=format_time(event.created_at),
                author=author_label(event.user_id),
                score=event.score,
                rules=html.escape(event_rules(event)),
            )
        )
    lines.append(tx.QUEUE_FOOTER)
    return "\n".join(lines)


def _reason(reason: str) -> str:
    return f": {html.escape(reason)}" if reason else ""


def render_case(card: CaseCard, *, include_text: bool, read_only: bool, now: int) -> str:
    """Карточка случая (HTML). ``include_text=False`` — без текста нарушения."""
    event = card.event
    lines = [
        tx.CASE_TITLE.format(id=event.id, when=format_time(event.created_at)),
        tx.CASE_AUTHOR.format(author=author_label(event.user_id, card.author)),
        tx.CASE_VERDICT.format(
            verdict=tx.VERDICTS.get(event.verdict, event.verdict), score=event.score
        ),
        tx.CASE_RULES.format(rules=html.escape(event_rules(event))),
        tx.CASE_ACTION.format(action=html.escape(event.action)),
        tx.CASE_STATUS.format(status=html.escape(card.status)),
    ]
    if include_text:
        if card.text:
            lines.append(tx.CASE_TEXT.format(text=html.escape(card.text)))
        else:
            lines.append(tx.CASE_TEXT_GONE)
    if card.punishments or card.warnings:
        lines.append(tx.CASE_HISTORY_TITLE)
        for item in card.punishments:
            until = ""
            if item.kind in ("mute", "ban"):
                until = (
                    tx.UNTIL_FOREVER
                    if item.until is None
                    else tx.UNTIL_DATE.format(when=format_time(item.until))
                )
            lines.append(
                tx.CASE_PUNISHMENT.format(
                    when=format_time(item.created_at),
                    kind=tx.KINDS.get(item.kind, item.kind),
                    until=until,
                    source=tx.SOURCES.get(item.source, item.source),
                    reason=_reason(item.reason),
                    revoked=tx.REVOKED if item.revoked_at is not None else "",
                )
            )
        for warning in card.warnings:
            active = warning.revoked_at is None and (
                warning.expires_at is None or warning.expires_at > now
            )
            lines.append(
                tx.CASE_WARNING.format(
                    when=format_time(warning.created_at),
                    reason=_reason(warning.reason),
                    state=tx.WARNING_ACTIVE if active else tx.WARNING_INACTIVE,
                )
            )
    else:
        lines.append(tx.CASE_HISTORY_EMPTY)
    if read_only:
        lines.append(tx.CASE_READ_ONLY)
    return "\n".join(lines)


# --- экспорт -------------------------------------------------------------------


class PeriodError(ValueError):
    """Период экспорта не разобран или длиннее максимума."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def parse_period(args: str | None) -> int:
    """Период в секундах: ``7d``, ``2w``, ``36h`` или число дней; по умолчанию 7d."""
    value = (args or "").strip().lower()
    if not value:
        return EXPORT_DEFAULT
    if value.isdigit():
        if len(value) > 4 or int(value) < 1:
            raise PeriodError(tx.EXPORT_TOO_LONG.format(max_days=EXPORT_MAX_DAYS))
        seconds = int(value) * DAY
    else:
        try:
            seconds = parse_duration(value)
        except DurationError as exc:
            raise PeriodError(tx.EXPORT_USAGE.format(max_days=EXPORT_MAX_DAYS)) from exc
    if seconds > EXPORT_MAX:
        raise PeriodError(tx.EXPORT_TOO_LONG.format(max_days=EXPORT_MAX_DAYS))
    return seconds


def _cell(value: str) -> str:
    """Защита от формул в Excel: ячейка не начинается с ``= + - @``."""
    if value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_row(event: Event) -> tuple[str, ...]:
    return (
        datetime.fromtimestamp(event.created_at, UTC).strftime("%Y-%m-%d %H:%M:%S"),
        str(event.id),
        "" if event.user_id is None else str(event.user_id),
        event.verdict,
        _cell(event_category(event)),
        str(event.score),
        _cell(event.action),
        _cell(case_status(event)),
    )


def build_csv(rows: tuple[tuple[str, ...], ...]) -> bytes:
    """CSV в UTF-8 с BOM (Excel открывает кириллицу без танцев)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(tx.EXPORT_HEADER)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")
