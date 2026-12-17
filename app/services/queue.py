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
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import aiosqlite

from app.analysis.base import Verdict, VerdictAction
from app.db.contract.protocol import Store
from app.db.repositories import Event, PunishmentRecord, Repositories, SeenUser, Warning
from app.texts import labels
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
            "DELETE FROM incident_texts WHERE platform = 'telegram' AND created_at < ?", (border,)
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
            INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at)
            VALUES ('telegram', ?, ?, ?, ?)
            ON CONFLICT(platform, event_id) DO UPDATE SET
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
            "SELECT text FROM incident_texts WHERE platform = 'telegram' AND event_id = ?",
            (event_id,),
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


# --- узкий порт запросов ------------------------------------------------------


@runtime_checkable
class QueueStore(Protocol):
    """Backend-neutral запросы ``/queue``, ``/case`` и ``/export``.

    Запросы команд по построению chat-scoped: пользовательская команда видит
    только переданный ``chat_id``. Текст инцидента отдаётся только если и
    событие, и строка текста принадлежат этому чату (никакого доступа по
    одному ``event_id``).
    """

    async def count_open_cases(self, chat_id: int) -> int: ...

    async def open_cases(self, chat_id: int, *, limit: int, offset: int) -> list[Event]: ...

    async def get_event(self, chat_id: int, event_id: int) -> Event | None: ...

    async def get_review_chat(self, event_id: int) -> int | None:
        """Исходный чат кнопки проверки, в том числе отправленной в лог-канал.

        Это только маршрутизация проверки прав, не чтение карточки или текста.
        Отсутствующий или неоднозначный ID не разрешается.
        """
        ...

    async def get_incident_text(
        self, chat_id: int, event_id: int, *, now: int | None = None
    ) -> str | None: ...

    async def get_author(self, chat_id: int, user_id: int) -> SeenUser | None: ...

    async def list_punishments(
        self, chat_id: int, user_id: int, *, limit: int
    ) -> list[PunishmentRecord]: ...

    async def list_warnings(self, chat_id: int, user_id: int, *, limit: int) -> list[Warning]: ...

    async def export_events(self, chat_id: int, *, since: int, limit: int) -> list[Event]: ...


class SqliteQueueStore:
    """SQLite-эталон порта: те же запросы, что были в ``QueueService``.

    ``IncidentTextStore`` остаётся источником текста (срок хранения и чистка
    просроченных — его забота); здесь добавляется только проверка, что текст
    и событие принадлежат одному чату. Коммитов нет: порт только читает.
    """

    #: Условие открытых случаев ровно как в SQLite-эталоне.
    OPEN_CASES_WHERE = (
        "platform = 'telegram' AND chat_id = ? "
        "AND verdict = 'review' AND action NOT LIKE 'manual:%'"
    )
    EVENT_COLUMNS = (
        "id, chat_id, message_id, user_id, verdict, score, findings_json, action, rule_id, "
        "created_at, auto_delete_confirmed_at"
    )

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

    async def count_open_cases(self, chat_id: int) -> int:
        async with self.conn.execute(
            f"SELECT COUNT(*) FROM events WHERE {self.OPEN_CASES_WHERE}", (chat_id,)
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def open_cases(self, chat_id: int, *, limit: int, offset: int) -> list[Event]:
        async with self.conn.execute(
            f"SELECT {self.EVENT_COLUMNS} FROM events WHERE {self.OPEN_CASES_WHERE} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (chat_id, limit, offset),
        ) as cur:
            rows = await cur.fetchall()
        return [Event.from_row(item) for item in rows]

    async def get_event(self, chat_id: int, event_id: int) -> Event | None:
        event = await self.repos.events.get(event_id)
        if event is None or event.chat_id != chat_id:
            return None
        return event

    async def get_review_chat(self, event_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT chat_id FROM events WHERE platform = 'telegram' AND id = ?", (event_id,)
        ) as cur:
            row = await cur.fetchone()
        return int(row[0]) if row is not None else None

    async def get_incident_text(
        self, chat_id: int, event_id: int, *, now: int | None = None
    ) -> str | None:
        # Событие и текст обязаны принадлежать одному чату: чужой текст по
        # event_id не отдаём, даже если строка текста помечена этим чатом.
        async with self.conn.execute(
            """
            SELECT 1 FROM incident_texts t
            JOIN events e ON e.platform = t.platform AND e.id = t.event_id AND e.chat_id = t.chat_id
            WHERE t.platform = 'telegram' AND t.event_id = ? AND t.chat_id = ?
            """,
            (event_id, chat_id),
        ) as cur:
            if await cur.fetchone() is None:
                return None
        return await self.texts.get(event_id, now=now)

    async def get_author(self, chat_id: int, user_id: int) -> SeenUser | None:
        return await self.repos.seen_users.get(chat_id, user_id)

    async def list_punishments(
        self, chat_id: int, user_id: int, *, limit: int
    ) -> list[PunishmentRecord]:
        return await self.repos.punishments.list_for_user(chat_id, user_id, limit=limit)

    async def list_warnings(self, chat_id: int, user_id: int, *, limit: int) -> list[Warning]:
        async with self.conn.execute(
            """
            SELECT id, chat_id, user_id, moderator_id, rule_id, reason,
                   created_at, expires_at, revoked_at
            FROM warnings WHERE platform = 'telegram' AND chat_id = ? AND user_id = ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (chat_id, user_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [Warning.from_row(item) for item in rows]

    async def export_events(self, chat_id: int, *, since: int, limit: int) -> list[Event]:
        async with self.conn.execute(
            f"""
            SELECT {self.EVENT_COLUMNS} FROM events
            WHERE platform = 'telegram' AND chat_id = ? AND created_at >= ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (chat_id, since, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [Event.from_row(item) for item in rows]


def queue_store_for(repos: Repositories | Store) -> QueueStore:
    """Взять порт выбранного бэкенда; legacy SQLite передаёт репозитории."""
    store = getattr(repos, "queue_store", None)
    if store is not None:
        return store
    if isinstance(getattr(repos.events, "conn", None), aiosqlite.Connection):
        return SqliteQueueStore(repos)
    raise TypeError("QueueStore не настроен для выбранного бэкенда")


# --- очередь и карточка -------------------------------------------------------


def case_status(event: Event) -> str:
    """Статус решения в CSV (с прежними значениями)."""
    if event.action.startswith("manual:"):
        return tx.STATUS_MANUAL.format(action=event.action.removeprefix("manual:"))
    if event.verdict == "review":
        return tx.STATUS_OPEN
    return tx.STATUS_AUTO


def _card_status(event: Event) -> str:
    if event.action.startswith("manual:"):
        return tx.CASE_STATUS_REVIEWED
    if event.verdict == "review":
        return tx.CASE_STATUS_OPEN
    return tx.CASE_STATUS_AUTO


def event_category(event: Event) -> str:
    """Категория главной находки (с наибольшим баллом); пусто, если находок нет."""
    if not event.findings:
        return ""
    top = max(event.findings, key=lambda item: (item.get("score", 0), item.get("rule_id", "")))
    return str(top.get("category", ""))


def event_reasons(event: Event) -> str:
    reasons = dict.fromkeys(
        labels.reason_label(
            str(item["rule_id"]), str(item.get("title") or ""), str(item.get("category") or "")
        )
        for item in event.findings
        if item.get("rule_id")
    )
    return ", ".join(reasons) or labels.reason_label(event.rule_id)


def format_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M")


def author_label(user_id: int | None, seen: SeenUser | None = None) -> str:
    """Автор для HTML: @ник или имя с id; уже экранирован."""
    if user_id is None:
        return tx.CASE_NO_AUTHOR
    if seen is not None and seen.username:
        return html.escape(f"@{seen.username} ({user_id})")
    if seen is not None and seen.full_name:
        return html.escape(f"{labels.clip(seen.full_name, 80)} ({user_id})")
    return f"ID {user_id}"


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
    """Очередь проверки, карточки случаев и экспорт журнала одного чата.

    По умолчанию работает через SQLite-эталон порта :class:`SqliteQueueStore`
    (как раньше — из ``repos``). PG-рантайм инъектирует готовый
    :class:`QueueStore` (``app.db.pg.bot_queue.PgBotQueueStore``) через ``store``.
    Обработчики выбирают порт через :func:`queue_store_for`.
    """

    def __init__(
        self,
        repos: Repositories | None = None,
        *,
        store: QueueStore | None = None,
        texts: IncidentTextStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.repos = repos
        self.clock = clock
        self.conn = getattr(getattr(repos, "events", None), "conn", None)
        if store is None:
            if repos is None:
                raise TypeError("QueueService: нужен repos или store")
            store = SqliteQueueStore(repos, texts=texts, clock=clock)
        self.store = store
        # Совместимость: текст по-прежнему доступен как ``service.texts``.
        self.texts = texts if texts is not None else getattr(store, "texts", None)

    async def open_cases(self, chat_id: int, *, page: int = 1) -> QueuePage:
        """Открытые случаи ручной проверки, новые сверху, по ``PAGE_SIZE``."""
        total = await self.store.count_open_cases(chat_id)
        pages = max(1, -(-total // PAGE_SIZE))
        page = max(1, min(page, pages))
        events = tuple(
            await self.store.open_cases(chat_id, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
        )
        return QueuePage(events=events, total=total, page=page, pages=pages)

    async def case(self, chat_id: int, event_id: int) -> CaseCard | None:
        """Карточка события этого чата; None — нет такого или оно из другого чата."""
        event = await self.store.get_event(chat_id, event_id)
        if event is None:
            return None
        now = int(self.clock())
        text = await self.store.get_incident_text(chat_id, event_id, now=now)
        author = None
        punishments: tuple[PunishmentRecord, ...] = ()
        warnings: tuple[Warning, ...] = ()
        if event.user_id is not None:
            author = await self.store.get_author(chat_id, event.user_id)
            punishments = tuple(
                await self.store.list_punishments(chat_id, event.user_id, limit=HISTORY_LIMIT)
            )
            warnings = tuple(
                await self.store.list_warnings(chat_id, event.user_id, limit=HISTORY_LIMIT)
            )
        return CaseCard(
            event=event,
            author=author,
            text=text,
            punishments=punishments,
            warnings=warnings,
            status=_card_status(event),
        )

    async def export(self, chat_id: int, *, period: int) -> ExportResult:
        """Строки CSV за период (старые сверху), не больше ``EXPORT_ROW_LIMIT``."""
        since = int(self.clock()) - period
        rows = await self.store.export_events(chat_id, since=since, limit=EXPORT_ROW_LIMIT + 1)
        truncated = len(rows) > EXPORT_ROW_LIMIT
        events = list(rows[:EXPORT_ROW_LIMIT])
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
                rules=html.escape(labels.clip(event_reasons(event), 140)),
            )
        )
    lines.append(tx.QUEUE_FOOTER)
    return "\n".join(lines)


def _reason(reason: str) -> str:
    return f": {html.escape(reason)}" if reason else ""


def _html_length(text: str) -> int:
    plain = html.unescape(re.sub(r"</?(?:b|blockquote)>", "", text))
    return len(plain.encode("utf-16-le")) // 2


def render_case(card: CaseCard, *, include_text: bool, read_only: bool, now: int) -> str:
    """Карточка случая (HTML). ``include_text=False`` — без текста нарушения."""
    event = card.event
    lines = [
        tx.CASE_TITLE.format(id=event.id, when=format_time(event.created_at)),
        tx.CASE_AUTHOR.format(author=author_label(event.user_id, card.author)),
        tx.CASE_VERDICT.format(
            verdict=labels.VERDICTS.get(event.verdict, "неизвестна"), score=event.score
        ),
        tx.CASE_RULES.format(rules=html.escape(labels.clip(event_reasons(event), 160))),
        tx.CASE_ACTION.format(action=labels.action_label(event.action)),
        tx.CASE_STATUS.format(status=card.status or _card_status(event)),
    ]
    history = _render_history(card, now)
    if include_text:
        if card.text:
            # Резервируем обязательный хвост даже при полном сокращении истории.
            tail = [tx.CASE_HISTORY_EMPTY]
            if history:
                tail = [tx.CASE_HISTORY_TITLE, tx.CASE_HISTORY_MORE.format(count=len(history))]
            if read_only:
                tail.append(tx.CASE_READ_ONLY)
            fixed_size = _html_length("\n".join([*lines, tx.CASE_TEXT.format(text=""), *tail]))
            budget = min(3300, max(0, 4096 - fixed_size))
            text = card.text.encode("utf-16-le")
            excerpt = card.text
            if len(text) > 2 * budget:
                excerpt = text[: 2 * max(0, budget - 1)].decode("utf-16-le", "ignore")
                if budget:
                    excerpt += "…"
            lines.append(tx.CASE_TEXT.format(text=html.escape(excerpt)))
        else:
            lines.append(tx.CASE_TEXT_GONE)
    if history:
        lines.append(tx.CASE_HISTORY_TITLE)
        # Оставляем место под пояснение о личных сообщениях и счётчик истории.
        remaining = 3900 - _html_length("\n".join(lines))
        for index, line in enumerate(history):
            remaining -= 1 + _html_length(line)
            if remaining < 0:
                lines.append(tx.CASE_HISTORY_MORE.format(count=len(history) - index))
                break
            lines.append(line)
    else:
        lines.append(tx.CASE_HISTORY_EMPTY)
    if read_only:
        lines.append(tx.CASE_READ_ONLY)
    return "\n".join(lines)


def _render_history(card: CaseCard, now: int) -> list[str]:
    lines = []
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
                kind=tx.KINDS.get(item.kind, "неизвестное ограничение"),
                until=until,
                source=tx.SOURCES.get(item.source, "источник неизвестен"),
                reason=_reason(labels.history_reason(item.reason)),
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
                reason=_reason(labels.history_reason(warning.reason)),
                state=tx.WARNING_ACTIVE if active else tx.WARNING_INACTIVE,
            )
        )
    return lines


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
    if value.isdecimal():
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
