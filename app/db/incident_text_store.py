"""Общий узкий фасет ``incident_texts``: тексты флаговых инцидентов.

Таблица ``incident_texts`` (PG — ``db/pg/schema.sql``, SQLite — миграция
``008_incident_texts``) хранит обрезанный текст сообщения только у флаговых
инцидентов. Условия хранения — те же, что у SQLite-хука
``app.services.queue.should_store_text``: вердикт ``review``/``block``,
сработавшие правила и не ``review_no_punish``. Расширять их нельзя: иначе в
БД попадут чистые сообщения и чувствительные тексты самоповреждения.

Модуль даёт три вещи:

* :class:`IncidentTextFacet` — протокол, от которого зависят сервисы. Он не
  импортирует драйвер; PG-реализация живёт в ``app.db.pg.incident_texts``;
* :func:`should_store_text` / :func:`clip_text` / :func:`retention_seconds` —
  единственные правила хранения, обрезки и срока для обоих бэкендов;
* :class:`SqliteIncidentTextStore` — platform-scoped SQLite-реализация;
* :func:`store_incident_text` — хук конвейера: сохраняет текст, если политика
  разрешает, и никогда не роняет модерацию.

Время везде — unix-секунды, ``now`` прокидывается аргументом (по умолчанию
берётся из ``clock``), поэтому тесты морозят время и идемпотентны.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from app.analysis.base import Verdict, VerdictAction

if TYPE_CHECKING:
    from app.db.repositories import Platform

logger = logging.getLogger(__name__)

DAY = 86400
#: Та же обрезка, что у SQLite-эталона: длиннее в БД не кладём.
TEXT_LIMIT = 2000
RETENTION_SETTING = "incident_text_retention_days"
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 365


def should_store_text(verdict: Verdict) -> bool:
    """Текст храним только у флаговых инцидентов: review/block со сработавшими правилами.

    Чистое сообщение (без находок) не хранится, даже если политика первого
    сообщения отправила его на проверку. Самоповреждение (``no_punish``) —
    тоже нет: это чувствительные данные, админы и так получают уведомление.
    """
    if verdict.action not in (VerdictAction.REVIEW, VerdictAction.BLOCK):
        return False
    return verdict.triggered and not verdict.no_punish


def clip_text(text: str) -> str:
    """Текст для хранения: обрезан по краям и до ``TEXT_LIMIT``; пустой — ``""``."""
    return (text or "").strip()[:TEXT_LIMIT]


def retention_seconds(days: int | None) -> int:
    """Срок хранения в секундах: ``None`` — 30 дней, границы 1..365 дней."""
    if days is None:
        days = DEFAULT_RETENTION_DAYS
    try:
        value = int(days)
    except (TypeError, ValueError):
        value = DEFAULT_RETENTION_DAYS
    return max(1, min(value, MAX_RETENTION_DAYS)) * DAY


@runtime_checkable
class IncidentTextFacet(Protocol):
    """Узкий фасет ``incident_texts``, одинаковый для SQLite и PostgreSQL.

    Никаких драйверных строк и исключений: только текст по ``event_id``.
    ``save`` идемпотентен по ``event_id`` (upsert) и не удаляет чужие строки.
    ``get`` отдаёт только живые тексты: SQLite-эталон чистит просроченное перед
    обращением (унаследованная семантика), PG фильтрует по TTL по ``created_at``
    без удаления, поэтому у PG ``purge`` — отдельная явная операция (её должна
    вызывать оркестрация, а не ``save``/``get``).
    """

    async def save(self, event_id: int, chat_id: int, text: str, *, now: int | None = None) -> bool:
        """Сохранить текст события; ``False`` — текст пустой и не сохранён."""
        ...

    async def get(self, event_id: int, *, now: int | None = None) -> str | None:
        """Текст события, если он ещё жив; просроченный не отдаётся."""
        ...

    async def purge(self, *, now: int | None = None) -> int:
        """Удалить тексты старше срока хранения; сколько строк удалено."""
        ...

    async def retention(self) -> int:
        """Текущий срок хранения в секундах."""
        ...


class SqliteIncidentTextStore:
    """SQLite-реализация фасета; VK дополнительно ограничен своим ботом."""

    def __init__(
        self,
        conn: Any,
        *,
        retention_days: int | None = None,
        clock: Callable[[], float] = time.time,
        platform: Platform = "telegram",
        bot_id: int | None = None,
    ) -> None:
        if platform not in ("telegram", "vk"):
            raise ValueError("неизвестная платформа")
        if platform == "vk" and (type(bot_id) is not int or bot_id <= 0):
            raise ValueError("для VK требуется bot_id")
        self.conn = conn
        self._retention_days = retention_days
        self._clock = clock
        self._platform = platform
        self._bot_id = bot_id

    def _now(self, now: int | None) -> int:
        return int(self._clock()) if now is None else now

    async def save(self, event_id: int, chat_id: int, text: str, *, now: int | None = None) -> bool:
        body = clip_text(text)
        if not body:
            return False
        now = self._now(now)
        await self.purge(now=now)
        async with self.conn.execute(
            """
            INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at)
            SELECT e.platform, e.id, e.chat_id, ?, ? FROM events e
            WHERE e.platform = ? AND e.id = ? AND (
                e.platform = 'telegram' OR (e.bot_id = ? AND e.chat_id = ? AND EXISTS (
                    SELECT 1 FROM chats c WHERE c.platform = e.platform AND c.chat_id = e.chat_id
                       AND c.bot_id = e.bot_id AND c.org_id IS e.org_id
                )))
            ON CONFLICT(platform, event_id) DO UPDATE SET
                text = excluded.text, created_at = excluded.created_at
            """,
            (body, now, self._platform, event_id, self._bot_id, chat_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def get(self, event_id: int, *, now: int | None = None) -> str | None:
        return await self._get(event_id, now=now)

    async def _get(
        self, event_id: int, *, chat_id: int | None = None, now: int | None = None
    ) -> str | None:
        await self.purge(now=now)
        async with self.conn.execute(
            """
            SELECT t.text FROM incident_texts t
            JOIN events e ON e.platform = t.platform AND e.id = t.event_id
            WHERE t.platform = ? AND t.event_id = ? AND (
                t.platform = 'telegram' OR (e.bot_id = ? AND t.chat_id = e.chat_id AND EXISTS (
                    SELECT 1 FROM chats c WHERE c.platform = e.platform AND c.chat_id = e.chat_id
                       AND c.bot_id = e.bot_id AND c.org_id IS e.org_id
                       AND (? IS NULL OR c.chat_id = ?)
                )))
            """,
            (self._platform, event_id, self._bot_id, chat_id, chat_id),
        ) as cur:
            row = await cur.fetchone()
        return str(row[0]) if row else None

    async def purge(self, *, now: int | None = None) -> int:
        border = self._now(now) - await self.retention()
        async with self.conn.execute(
            """
            DELETE FROM incident_texts WHERE platform = ? AND created_at < ? AND (
                platform = 'telegram' OR event_id IN (
                    SELECT id FROM events WHERE platform = 'vk' AND bot_id = ?
                ))
            """,
            (self._platform, border, self._bot_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return int(changed)

    async def retention(self) -> int:
        if self._retention_days is not None:
            return retention_seconds(self._retention_days)
        async with self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (RETENTION_SETTING,)
        ) as cur:
            row = await cur.fetchone()
        return retention_seconds(row[0] if row else None)


async def store_incident_text(
    store: IncidentTextFacet | None,
    event_id: int,
    chat_id: int,
    text: str,
    verdict: Verdict,
    *,
    now: int | None = None,
) -> bool:
    """Хук конвейера: сохранить текст, если вердикт флаговый.

    Никогда не роняет модерацию: нет стора или упала запись — просто
    ``False``. Условие хранения проверяется до обращения к БД, чтобы
    чистые сообщения и ``review_no_punish`` не доходили до неё вовсе.
    """
    if store is None or not should_store_text(verdict):
        return False
    try:
        return await store.save(event_id, chat_id, text, now=now)
    except Exception as exc:  # noqa: BLE001 - сбой текста не должен срывать наказание
        # Логируем только класс ошибки и ID: str(exc) и драйверный DETAIL могут
        # содержать сам текст сообщения, поэтому ни exc_info, ни сообщение в лог
        # не попадают.
        logger.error(
            "не удалось сохранить текст инцидента %s: %s",
            event_id,
            type(exc).__name__,
        )
        return False


__all__ = [
    "DAY",
    "DEFAULT_RETENTION_DAYS",
    "IncidentTextFacet",
    "MAX_RETENTION_DAYS",
    "RETENTION_SETTING",
    "SqliteIncidentTextStore",
    "TEXT_LIMIT",
    "clip_text",
    "retention_seconds",
    "should_store_text",
    "store_incident_text",
]
