"""Аналитические read-модели дашборда на PostgreSQL (``AnalyticsStore``).

Зачем отдельный модуль
----------------------
``app.db.sqlite_store.SqliteAnalyticsStore`` — эталон *формы* ответов, но он
режет страницы в Python (``LIMIT/OFFSET``) и считает числа ``COUNT(*)`` по всей
истории ``events``. На реальном масштабе (миллионы событий в партиционированной
по месяцам таблице) это неприемлемо, поэтому здесь:

* **keyset-пагинация** через ``app.db.cursor`` (opaque-формат ``{"k": [...]}``),
  никаких ``OFFSET``. Ключи (задокументированы и стабильны):

  - события и карантин — ``(created_at, id) DESC``: ``id`` (identity) однозначно
    разрешает равные ``created_at``, поэтому страницы не «плывут» между
    запросами и не теряют/не дублируют строки;
  - чаты — ``chat_id ASC``: это PK, уникальный и неизменяемый ключ (порядок
    совпадает с эталоном SQLite, ``ORDER BY c.chat_id``), плюс index-only скан;
  - участники (``seen_users``) — ``(last_seen, chat_id, user_id) DESC``:
    ``last_seen`` не уникален, поэтому пара ``(chat_id, user_id)`` (PK) работает
    tie-breaker-ом;
  - наказания — ``(created_at, id) DESC`` как у событий.

* **числа — из предагрегатов** ``chat_counters`` (счётчики по чату) и
  ``stats_daily`` (суточный роллап по вердиктам). ``COUNT(*)`` по ``events``
  остался только как осознанный fallback: он включается лишь когда счётчики
  ещё никто не заполнял (пустая таблица счётчиков), чтобы дашборд не показывал
  нули на свежей базе. В ответе это видно по ключу ``total_source``
  (``chat_counters`` / ``stats_daily`` / ``count`` / ``None``).

* **row-конвенция SQLite** (``app.db.contract.models``): ``findings::text AS
  findings_json``, ``options_json::text AS options_json``, булевы — настоящие
  ``bool``. Поэтому DTO собираются одинаково для обоих бэкендов.

Мультитенантность
-----------------
Все методы, кроме ``get_health``, org-scoped, но трактовка ``org_id=None`` —
**как у эталона** (``SqliteAnalyticsStore`` -> ``web.db_api``):

* ``org_id=None`` — без ограничения по организации (гостевой обзор демо-сайта:
  видны данные всех арендаторов, включая чаты без организации);
* ``org_id=<id>`` — только строки этой организации (условие ``org_id = $n``);
* ``org_id=0`` — обычное равенство: аккаунт без организации получает пусто
  (``web/app.py`` подставляет ``0`` залогиненному пользователю без организации).

``events``/``warnings``/``punishments`` несут денормализованный ``org_id``, поэтому
выборка организации не требует списка ``chat_id IN (...)``.

Запросы параметризованы (``$1..$n``); имена таблиц нигде не подставляются из
ввода — только из белых списков модуля.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from app.db.contract.errors import Unavailable
from app.db.contract.models import Page, now_ts
from app.db.cursor import decode_after, encode_after

__all__ = ["PgAnalyticsStore"]

#: Корень репозитория (``app/db/pg/analytics.py`` -> ``parents[3]``).
PROJECT_ROOT = Path(__file__).resolve().parents[3]
_RULES_PATH = PROJECT_ROOT / "app" / "analysis" / "data" / "rules.json"

# Подписи вердиктов/категорий. Дублируют ``web/db_api.py`` намеренно: ``app``
# не должен импортировать ``web`` (это цикл web -> app.db -> web).
VERDICT_LABELS: Mapping[str, str] = {
    "allow": "Разрешено",
    "review": "Карантин",
    "block": "Заблокировано",
}
CATEGORY_LABELS: Mapping[str, str] = {
    "RECRUITMENT": "Вербовка / дроперство",
    "EXTREMISM": "Экстремизм",
    "VIOLENCE": "Насилие и угрозы",
    "ILLEGAL_GOODS": "Запрещённые товары",
    "SCAM": "Фишинг и мошенничество",
    "SELF_HARM": "Самоповреждение",
    "PRIVACY": "Приватность / доксинг",
    "SPAM": "Спам и реклама",
    "SUSPICIOUS": "Подозрительное",
}

#: Таблицы, которые показывает ``/api/health`` (как в `web/db_api.py`).
#: ``events`` в списке нет: его число берётся из ``chat_counters``.
HEALTH_TABLES: tuple[str, ...] = (
    "chats",
    "chat_filters",
    "warnings",
    "seen_users",
    "punishments",
    "staff",
    "reports",
    "immunities",
    "lockdowns",
    "incident_texts",
    "chat_rules",
)

_MAX_LIMIT = 500
_MAX_USERS_LIMIT = 1000
_DEFAULT_DAYS = 14
_MAX_DAYS = 90
_EPOCH_DATE = dt.date(1970, 1, 1)

# --------------------------------------------------------------- события ----
# Колонки в row-конвенции SQLite: findings -> text, текст инцидента join-ом.
_EVENT_COLUMNS = """
    e.id, e.chat_id, e.message_id, e.user_id, e.verdict, e.score,
    e.findings::text AS findings_json, e.action, e.rule_id, e.created_at,
    t.text AS incident_text
"""

_EVENTS_PAGE_SQL = f"""
    SELECT {_EVENT_COLUMNS}
    FROM events e
    LEFT JOIN incident_texts t ON t.event_id = e.id
    WHERE {{where}}
    ORDER BY e.created_at DESC, e.id DESC
    LIMIT {{limit}}
"""

_QUARANTINE_WHERE = "e.verdict = 'review' AND e.action NOT LIKE 'manual:%'"


def _clamp(value: Any, low: int, high: int) -> int:
    """Ограничить ``value`` диапазоном ``[low, high]`` (не падая на мусоре)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = low
    return max(low, min(number, high))


def _rows(records: Iterable[Any]) -> list[dict[str, Any]]:
    """Привести записи драйвера к обычным словарям."""
    return [dict(record) for record in records]


def _parse_findings(raw: Any) -> list[dict[str, Any]]:
    """``findings_json`` -> список словарей (мусор трактуем как пусто)."""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, Mapping):
        return [dict(raw)]
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _event_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Строка события в форме ``web.db_api.list_events`` (для ``Page[EventOut]``)."""
    item = dict(row)
    findings = _parse_findings(item.pop("findings_json", None))
    item["findings"] = findings
    item["verdict_label"] = VERDICT_LABELS.get(str(item.get("verdict")), item.get("verdict"))
    categories = sorted({str(f.get("category")) for f in findings if f.get("category")})
    item["categories"] = categories
    item["category"] = categories[0] if categories else None
    item["text"] = item.pop("incident_text", None)
    return item


def _int_keys(cursor: str | None, size: int) -> list[int] | None:
    """Декодировать keyset-курсор в список ``size`` целых; мусор -> ``None``."""
    values = decode_after(cursor)
    if values is None or len(values) != size:
        return None
    try:
        return [int(value) for value in values]
    except (TypeError, ValueError):
        return None


def _page(
    items: list[dict[str, Any]], next_cursor: str | None, total: int | None
) -> dict[str, Any]:
    """Конверт ``Page`` контракта + best-effort ``total`` и его источник."""
    page = Page(items=items, next_cursor=next_cursor)
    return {"items": page.items, "next_cursor": page.next_cursor, "total": total}


class _Where:
    """Сборщик ``WHERE``-условий с автонумерацией позиционных параметров."""

    def __init__(self) -> None:
        self.clauses: list[str] = []
        self.params: list[Any] = []

    def add(self, clause: str, *values: Any) -> _Where:
        """Добавить условие; ``?`` в шаблоне заменяются на ``$n`` по порядку."""
        for value in values:
            self.params.append(value)
            clause = clause.replace("?", f"${len(self.params)}", 1)
        self.clauses.append(clause)
        return self

    def placeholder(self, value: Any) -> str:
        """Добавить параметр и вернуть его плейсхолдер (для ``LIMIT``/``OFFSET``)."""
        self.params.append(value)
        return f"${len(self.params)}"

    def sql(self) -> str:
        """Склеить условия через ``AND``; пусто -> ``TRUE``."""
        return " AND ".join(self.clauses) if self.clauses else "TRUE"


def _org_clause(where: _Where, clause: str, org_id: int | None) -> _Where:
    """Добавить условие организации, только когда она известна.

    ``org_id=None`` — гостевой обзор демо-сайта: фильтра нет (видны все
    арендаторы), поэтому ``clause`` не добавляется вовсе. ``org_id=0`` —
    аккаунт без организации: это обычное равенство, которое ничего не находит.
    """
    return where.add(clause, org_id) if org_id is not None else where


class PgAnalyticsStore:
    """``AnalyticsStore`` на пуле ``asyncpg`` (или на одном соединении).

    Пул не закрывается: владелец жизненного цикла — ``open_pg_bundle``
    (``app/db/pg/store.py``). Допускается передать и одиночное соединение —
    это удобно в тестах и для одного скрипта.
    """

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    # ----------------------------------------------------------- plumbing --

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """Соединение из пула (``pool.acquire``) либо само переданное соединение."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    async def _fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        """``SELECT`` -> список словарей; ошибки драйвера -> ``Unavailable``."""
        try:
            async with self._connection() as conn:
                return _rows(await conn.fetch(sql, *params))
        except Exception as exc:  # noqa: BLE001 - наружу отдаём только контракт
            raise Unavailable(f"аналитика PostgreSQL недоступна: {exc}") from exc

    async def _fetchrow(self, sql: str, *params: Any) -> dict[str, Any] | None:
        """Одна строка или ``None``."""
        rows = await self._fetch(sql, *params)
        return rows[0] if rows else None

    async def _fetchval(self, sql: str, *params: Any) -> Any:
        """Первое значение первой строки (или ``None``)."""
        row = await self._fetchrow(sql, *params)
        return None if row is None else next(iter(row.values()))

    async def ping(self) -> bool:
        """Дешёвый пробник живости (не входит в ``AnalyticsStore``, но полезен)."""
        try:
            async with self._connection() as conn:
                await conn.fetchval("SELECT 1")
        except Exception:  # noqa: BLE001 - пробник не должен бросать
            return False
        return True

    # ------------------------------------------------------------- здоровье --

    async def get_health(self) -> dict[str, Any]:
        """Счётчики по таблицам; ``events`` — из ``chat_counters``, без ``COUNT(*)``.

        ``events`` партиционирован по месяцам, поэтому честный ``COUNT(*)`` по нему
        читает всю историю. Основной путь: сумма ``chat_counters.events_total``.
        Fallback ``COUNT(*)`` включается, только если счётчики пусты (свежая база,
        куда писал кто-то мимо приложения).
        """
        columns = ",\n            ".join(
            f"(SELECT count(*) FROM {table}) AS {table}" for table in HEALTH_TABLES
        )
        row = await self._fetchrow(f"SELECT\n            {columns}")
        tables: dict[str, int] = (
            {name: int(row.get(name) or 0) for name in HEALTH_TABLES} if row else {}
        )
        counter = await self._fetchrow(
            "SELECT count(*) AS rows, COALESCE(sum(events_total), 0) AS total FROM chat_counters"
        )
        if counter and int(counter["rows"]) > 0:
            tables["events"] = int(counter["total"])
        else:  # fallback: счётчики не ведутся
            tables["events"] = int(await self._fetchval("SELECT count(*) FROM events") or 0)
        tables["chat_counters"] = int(counter["rows"]) if counter else 0
        return {"status": "ok", "generated_at": now_ts(), "tables": tables}

    # ------------------------------------------------------------------ чаты --

    _CHAT_COLUMNS = """
        c.chat_id, c.title, c.enabled, c.mode, c.review_threshold, c.block_threshold,
        c.max_warnings, c.mute_duration, c.ban_duration, c.log_channel_id,
        c.first_message_action, c.edit_policy, c.limit_action, c.limit_duration,
        c.org_id, c.added_by, c.created_at, c.updated_at
    """

    async def list_chats(
        self,
        *,
        now: int | None = None,
        org_id: int | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Чаты организации с предагрегированными счётчиками (keyset по ``chat_id``).

        Ключ ``chat_id ASC``: PK, неизменяем, порядок совпадает с SQLite-эталоном
        (``ORDER BY c.chat_id``), а сам скан идёт по первичному ключу без сортировки.

        ``org_id=None`` — все чаты (гостевой обзор демо); ``org_id=0`` — пусто.
        """
        timestamp = now_ts(now)
        page_size = _clamp(limit, 1, _MAX_LIMIT)
        keys = _int_keys(cursor, 1)

        where = _org_clause(_Where(), "c.org_id = ?", org_id)
        if keys is not None:
            where.add("c.chat_id > ?", keys[0])
        where.params.append(timestamp)
        ts = f"${len(where.params)}"
        where.params.append(timestamp)
        ts2 = f"${len(where.params)}"
        limit_sql = where.placeholder(page_size + 1)

        # Счётчики берём из chat_counters; коррелированные подзапросы исполняются
        # только для чатов БЕЗ строки счётчиков (COALESCE ленив), т.е. максимум
        # `limit` раз на страницу — и это единственное место с COUNT(*).
        sql = f"""
            SELECT {self._CHAT_COLUMNS},
                COALESCE(cc.events_total, (
                    SELECT count(*) FROM events e WHERE e.chat_id = c.chat_id
                )) AS events_total,
                COALESCE(cc.blocks_total, (
                    SELECT count(*) FROM events e
                    WHERE e.chat_id = c.chat_id AND e.verdict = 'block'
                )) AS blocks_total,
                COALESCE(cc.reviews_open, (
                    SELECT count(*) FROM events e
                    WHERE e.chat_id = c.chat_id AND {_QUARANTINE_WHERE}
                )) AS quarantine_open,
                COALESCE(cc.warnings_active, (
                    SELECT count(*) FROM warnings w
                    WHERE w.chat_id = c.chat_id AND w.revoked_at IS NULL
                      AND (w.expires_at IS NULL OR w.expires_at > {ts})
                )) AS warnings_active,
                COALESCE(cc.punishments_active, (
                    SELECT count(*) FROM punishments p
                    WHERE p.chat_id = c.chat_id AND p.revoked_at IS NULL
                      AND p.kind IN ('mute', 'ban')
                      AND (p.until IS NULL OR p.until > {ts2})
                )) AS punishments_active,
                COALESCE(cc.staff_count, (
                    SELECT count(*) FROM staff s WHERE s.chat_id = c.chat_id
                )) AS staff_count,
                COALESCE(cc.members_seen, (
                    SELECT count(*) FROM seen_users u WHERE u.chat_id = c.chat_id
                )) AS members_seen,
                cc.last_event_at
            FROM chats c
            LEFT JOIN chat_counters cc ON cc.chat_id = c.chat_id
            WHERE {where.sql()}
            ORDER BY c.chat_id
            LIMIT {limit_sql}
        """
        rows = await self._fetch(sql, *where.params)
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        chats = _rows(rows)
        for chat in chats:
            chat["enabled"] = bool(chat["enabled"])
        next_cursor = encode_after([chats[-1]["chat_id"]]) if has_more and chats else None
        total = await self._chats_total(org_id)
        return _page(chats, next_cursor, total)

    async def _chats_total(self, org_id: int | None) -> int:
        """Число чатов: ``chats`` маленькая таблица, а не история событий.

        ``org_id=None`` — все чаты (гостевой обзор демо), иначе — только свои.
        """
        if org_id is None:
            return int(await self._fetchval("SELECT count(*) FROM chats") or 0)
        return int(
            await self._fetchval("SELECT count(*) FROM chats WHERE org_id = $1", org_id) or 0
        )

    async def get_chat(
        self, chat_id: int, *, now: int | None = None, org_id: int | None = None
    ) -> dict[str, Any] | None:
        """Один чат организации с фильтрами и правилом чата (форма ``db_api.get_chat``).

        ``org_id=None`` — чат ищется только по ``chat_id`` (гостевой обзор демо);
        при известной организации к выборке добавляется ``org_id = $2``, поэтому
        чужой чат не отдаётся.
        """
        if org_id is None:
            row = await self._fetchrow(
                f"SELECT {self._CHAT_COLUMNS} FROM chats c WHERE c.chat_id = $1", chat_id
            )
        else:
            row = await self._fetchrow(
                f"SELECT {self._CHAT_COLUMNS} FROM chats c WHERE c.chat_id = $1 AND c.org_id = $2",
                chat_id,
                org_id,
            )
        if row is None:
            return None
        chat = dict(row)
        chat["enabled"] = bool(chat["enabled"])
        filters = await self._fetch(
            """
            SELECT detector, enabled, weight, threshold, options_json::text AS options_json
            FROM chat_filters WHERE chat_id = $1 ORDER BY detector
            """,
            chat_id,
        )
        items: list[dict[str, Any]] = []
        for filter_row in filters:
            item = dict(filter_row)
            item["enabled"] = bool(item["enabled"])
            raw = item.pop("options_json", None)
            try:
                item["options"] = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
            except (TypeError, ValueError):
                item["options"] = {}
            items.append(item)
        chat["filters"] = items
        rules = await self._fetchrow(
            "SELECT text, updated_by, updated_at FROM chat_rules WHERE chat_id = $1", chat_id
        )
        chat["rules"] = rules
        return chat

    # -------------------------------------------------------------- события --

    async def list_events(
        self,
        *,
        chat_id: int | None = None,
        verdict: str | None = None,
        rule_id: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        org_id: int | None = None,
    ) -> dict[str, Any]:
        """Журнал инцидентов организации: keyset по ``(created_at, id) DESC``.

        Курсор — ``{"k": [created_at, id]}``; сравнение кортежем
        ``(created_at, id) < ($c, $i)`` даёт «строго после последней строки» без
        ``OFFSET``: страницы не съезжают при вставках в начало и не дублируют
        строки, а равные ``created_at`` разрешаются по ``id``.

        ``org_id=None`` — журнал всех организаций (гостевой обзор демо).
        """
        page_size = _clamp(limit, 1, _MAX_LIMIT)
        where = _org_clause(_Where(), "e.org_id = ?", org_id)
        if chat_id is not None:
            where.add("e.chat_id = ?", chat_id)
        if verdict:
            where.add("e.verdict = ?", verdict)
        if rule_id:
            where.add("e.rule_id = ?", rule_id)
        keys = _int_keys(cursor, 2)
        if keys is not None:
            where.add("(e.created_at, e.id) < (?, ?)", keys[0], keys[1])
        limit_sql = where.placeholder(page_size + 1)

        sql = _EVENTS_PAGE_SQL.format(where=where.sql(), limit=limit_sql)
        rows = await self._fetch(sql, *where.params)
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        items = [_event_row(row) for row in rows]
        next_cursor = (
            encode_after([items[-1]["created_at"], items[-1]["id"]]) if has_more and items else None
        )
        total, source = await self._events_total(org_id, chat_id=chat_id, verdict=verdict)
        payload = _page(items, next_cursor, total)
        payload["total_source"] = source
        return payload

    async def _events_total(
        self, org_id: int | None, *, chat_id: int | None = None, verdict: str | None = None
    ) -> tuple[int | None, str | None]:
        """``total`` для страницы событий **без** ``COUNT(*)`` по истории.

        * без фильтра вердикта — ``sum(chat_counters.events_total)``;
        * с вердиктом — ``sum(stats_daily.cnt)`` по этому вердикту (суточный роллап);
        * если счётчики пусты — честный ``COUNT(*)`` (fallback, ``source="count"``).

        ``org_id=None`` — сумма по всем организациям (гостевой обзор демо).
        """
        counter = await self._fetchrow("SELECT count(*) AS rows FROM chat_counters")
        counters_ready = bool(counter and int(counter["rows"]) > 0)
        if counters_ready:
            table, column = (
                ("chat_counters", "events_total") if verdict is None else ("stats_daily", "cnt")
            )
            where = _org_clause(_Where(), "org_id = ?", org_id)
            if verdict is not None:
                where.add("verdict = ?", verdict)
            if chat_id is not None:
                where.add("chat_id = ?", chat_id)
            total = await self._fetchval(
                f"SELECT COALESCE(sum({column}), 0) AS n FROM {table} WHERE {where.sql()}",
                *where.params,
            )
            return int(total or 0), ("chat_counters" if verdict is None else "stats_daily")

        # Fallback: счётчики не ведутся (свежая база) — считаем напрямую.
        where = _org_clause(_Where(), "e.org_id = ?", org_id)

        if chat_id is not None:
            where.add("e.chat_id = ?", chat_id)
        if verdict:
            where.add("e.verdict = ?", verdict)
        total = await self._fetchval(
            f"SELECT count(*) AS n FROM events e WHERE {where.sql()}", *where.params
        )
        return int(total or 0), "count"

    async def list_quarantine(
        self, *, limit: int = 100, cursor: str | None = None, org_id: int | None = None
    ) -> dict[str, Any]:
        """Очередь ручной проверки: ``review`` без ``manual:*``, keyset по ``(created_at, id)``.

        ``open`` — реальный размер очереди из ``chat_counters.reviews_open``
        (а не длина страницы, как в SQLite-эталоне): экран карантина показывает
        его бейджем. ``org_id=None`` — очередь всех организаций (гостевой обзор).
        """
        page_size = _clamp(limit, 1, _MAX_LIMIT)
        where = _org_clause(_Where(), "e.org_id = ?", org_id).add(_QUARANTINE_WHERE)
        keys = _int_keys(cursor, 2)
        if keys is not None:
            where.add("(e.created_at, e.id) < (?, ?)", keys[0], keys[1])
        limit_sql = where.placeholder(page_size + 1)

        sql = _EVENTS_PAGE_SQL.format(where=where.sql(), limit=limit_sql)
        rows = await self._fetch(sql, *where.params)
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        items = [_event_row(row) for row in rows]
        next_cursor = (
            encode_after([items[-1]["created_at"], items[-1]["id"]]) if has_more and items else None
        )
        open_total, source = await self._quarantine_open(org_id)
        payload = _page(items, next_cursor, open_total)
        payload["open"] = open_total
        payload["total_source"] = source
        return payload

    async def _quarantine_open(self, org_id: int | None) -> tuple[int, str]:
        """Размер открытой очереди карантина: счётчик ``reviews_open`` или ``COUNT(*)``.

        ``org_id=None`` — очередь всех организаций (гостевой обзор демо).
        """
        counted = _org_clause(_Where(), "org_id = ?", org_id)
        counter = await self._fetchrow(
            f"SELECT count(*) AS rows FROM chat_counters WHERE {counted.sql()}", *counted.params
        )
        if counter and int(counter["rows"]) > 0:
            total = await self._fetchval(
                "SELECT COALESCE(sum(reviews_open), 0) AS n "
                f"FROM chat_counters WHERE {counted.sql()}",
                *counted.params,
            )
            return int(total or 0), "chat_counters"
        where = _org_clause(_Where(), "e.org_id = ?", org_id).add(_QUARANTINE_WHERE)
        total = await self._fetchval(
            f"SELECT count(*) AS n FROM events e WHERE {where.sql()}", *where.params
        )
        return int(total or 0), "count"

    # -------------------------------------------------------------- дашборд --

    async def dashboard_stats(
        self, *, days: int = _DEFAULT_DAYS, now: int | None = None, org_id: int | None = None
    ) -> dict[str, Any]:
        """KPI/график/вердикты — из ``stats_daily``, без скана всей истории ``events``.

        ``stats_daily`` — суточный роллап ``(chat_id, day, verdict) -> cnt``, поэтому
        окно ``days`` читает ``days × chats × 3`` строк вместо миллионов событий.
        Категории нарушений из роллапа не выводятся (там только вердикты), поэтому
        они считаются по ``findings`` событий **за 7 дней** — это ограниченное окно
        с прунингом партиций, а не история целиком.

        ``org_id=None`` — агрегаты по всем арендаторам (гостевой обзор демо);
        ``org_id=0`` — нули (аккаунт без привязанных чатов).
        """
        timestamp = now_ts(now)
        window = _clamp(days, 1, _MAX_DAYS)
        start = timestamp - window * 86400
        week_start = timestamp - 7 * 86400
        first_day = start // 86400
        today_day = timestamp // 86400

        chats = (await self.list_chats(org_id=org_id, limit=_MAX_LIMIT))["items"]
        verdicts, daily_buckets, source = await self._daily(org_id, first_day, today_day)
        if source == "count":
            # Роллап пуст: считаем окно по событиям (ограничено `start`, не история).
            where = _org_clause(_Where(), "e.org_id = ?", org_id)
            where.add("e.created_at >= ?", start)
            rows = await self._fetch(
                f"""
                SELECT (e.created_at / 86400) AS day, e.verdict, count(*) AS cnt
                FROM events e WHERE {where.sql()}
                GROUP BY 1, 2
                """,
                *where.params,
            )
            for row in rows:
                if int(row["day"]) < first_day:
                    continue
                verdict = str(row["verdict"])
                count = int(row["cnt"])
                verdicts[verdict] = verdicts.get(verdict, 0) + count
                bucket = daily_buckets.setdefault(
                    int(row["day"]), {"total": 0, "blocks": 0, "reviews": 0}
                )
                bucket["total"] += count
                if verdict == "block":
                    bucket["blocks"] += count
                elif verdict == "review":
                    bucket["reviews"] += count

        kpis = {
            "events_total": sum(verdicts.values()),
            "chats_total": len(chats),
            "chats_linked": len(chats),
            "chats_enabled": sum(1 for chat in chats if chat["enabled"]),
            "block_total": verdicts.get("block", 0),
            "review_total": verdicts.get("review", 0),
            "allow_total": verdicts.get("allow", 0),
            "warnings_active": sum(int(chat["warnings_active"] or 0) for chat in chats),
            "punishments_active": sum(int(chat["punishments_active"] or 0) for chat in chats),
            "members_seen": sum(int(chat["members_seen"] or 0) for chat in chats),
        }
        categories = await self._categories(org_id, week_start)
        return {
            "generated_at": timestamp,
            "days": window,
            "org_id": org_id,
            "kpis": kpis,
            "verdicts": {
                "allow": verdicts.get("allow", 0),
                "review": verdicts.get("review", 0),
                "block": verdicts.get("block", 0),
            },
            "daily": self._daily_series(first_day, today_day, daily_buckets),
            "categories": categories,
            "chats": [
                {
                    "chat_id": chat["chat_id"],
                    "title": chat["title"],
                    "enabled": chat["enabled"],
                    "mode": chat["mode"],
                    "events_total": chat["events_total"],
                    "blocks_total": chat["blocks_total"],
                    "quarantine_open": chat["quarantine_open"],
                    "staff_count": chat["staff_count"],
                    "members_seen": chat["members_seen"],
                }
                for chat in chats
            ],
            "total_source": source,
        }

    async def _daily(
        self, org_id: int | None, first_day: int, today_day: int
    ) -> tuple[dict[str, int], dict[int, dict[str, int]], str]:
        """Суточные суммы из ``stats_daily`` -> вердикты + корзины графика.

        Источник ``"count"`` в ответе значит «роллап пуст» — вызывающий считает
        окно по событиям (fallback для свежей базы, где ``stats_daily`` не ведётся).
        ``org_id=None`` — роллап всех организаций (гостевой обзор демо).
        """
        where = _org_clause(_Where(), "sd.org_id = ?", org_id)
        where.add("sd.day >= ?", _EPOCH_DATE + dt.timedelta(days=first_day))
        where.add("sd.day <= ?", _EPOCH_DATE + dt.timedelta(days=today_day))
        rows = await self._fetch(
            f"""
            SELECT (sd.day - DATE '1970-01-01') AS day, sd.verdict, sum(sd.cnt) AS cnt
            FROM stats_daily sd
            WHERE {where.sql()}
            GROUP BY 1, 2
            """,
            *where.params,
        )
        if not rows:
            return {}, {}, "count"
        verdicts: dict[str, int] = {}
        buckets: dict[int, dict[str, int]] = {}
        for row in rows:
            verdict = str(row["verdict"])
            count = int(row["cnt"])
            verdicts[verdict] = verdicts.get(verdict, 0) + count
            if int(row["day"]) < first_day:
                continue
            bucket = buckets.setdefault(int(row["day"]), {"total": 0, "blocks": 0, "reviews": 0})
            bucket["total"] += count
            if verdict == "block":
                bucket["blocks"] += count
            elif verdict == "review":
                bucket["reviews"] += count
        return verdicts, buckets, "stats_daily"

    @staticmethod
    def _daily_series(
        first_day: int, today_day: int, buckets: Mapping[int, Mapping[str, int]]
    ) -> list[dict[str, Any]]:
        """Непрерывный ряд ``[first_day, today_day]`` (пустые дни — нули).

        Подпись считается в UTC: сутки в БД тоже UTC, иначе на машине с
        отрицательным смещением дата съезжала бы на день.
        """
        series: list[dict[str, Any]] = []
        for day in range(first_day, today_day + 1):
            bucket = buckets.get(day, {})
            stamp = _EPOCH_DATE + dt.timedelta(days=day)
            series.append(
                {
                    "day": day,
                    "date": stamp.strftime("%d.%m"),
                    "total": int(bucket.get("total", 0)),
                    "blocks": int(bucket.get("blocks", 0)),
                    "reviews": int(bucket.get("reviews", 0)),
                }
            )
        return series

    async def _categories(self, org_id: int | None, week_start: int) -> list[dict[str, Any]]:
        """Топ категорий нарушений за 7 дней по ``findings`` событий организации.

        Окно ограничено ``created_at >= week_start``, поэтому на партиционированной
        ``events`` читаются только партиции окна (pruning), а не вся история.
        Категории агрегируются в PostgreSQL (``jsonb_array_elements``): наружу
        уходит по строке на категорию вместо мегабайтов ``findings``. При равных
        ``count`` порядок задаёт код категории — ответ стабилен между прогонами.

        ``org_id=None`` — категории всех организаций (гостевой обзор демо).
        """
        where = _org_clause(_Where(), "e.org_id = ?", org_id)
        where.add("e.created_at >= ?", week_start)
        rows = await self._fetch(
            f"""
            SELECT (f->>'category') AS category, count(*) AS cnt
            FROM events e
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE jsonb_typeof(e.findings)
                     WHEN 'array' THEN e.findings
                     -- как ``_parse_findings``: одиночный объект = одно срабатывание
                     WHEN 'object' THEN jsonb_build_array(e.findings)
                     ELSE '[]'::jsonb
                END
            ) AS f
            WHERE {where.sql()}
              AND jsonb_typeof(f) = 'object'
              AND f ? 'category'
              -- как ``if category:`` в прежнем Python-коде: null/"" не считаем
              AND COALESCE(f->>'category', '') <> ''
            GROUP BY 1
            ORDER BY cnt DESC, category
            """,
            *where.params,
        )
        # Counter сохраняет порядок вставки (уже cnt DESC, category ASC), поэтому
        # most_common() ниже не переставляет равные счётчики.
        counter: Counter[str] = Counter({str(row["category"]): int(row["cnt"]) for row in rows})
        total = sum(counter.values()) or 1
        return [
            {
                "code": code,
                "label": CATEGORY_LABELS.get(code, code),
                "count": count,
                "pct": round(count * 100 / total),
            }
            for code, count in counter.most_common()
        ]

    # --------------------------------------------------------------- правила --

    async def list_rules(
        self, *, chat_id: int | None = None, org_id: int | None = None
    ) -> dict[str, Any]:
        """Фильтры чата + топ сработавших правил организации.

        Топ правил — единственный агрегат по событиям (``GROUP BY rule_id``): в
        схеме нет роллапа «правило -> счётчик», поэтому читаем по индексу
        ``idx_events_org_created`` в пределах организации. Это долг: при росте
        истории нужен rollup ``stats_daily_rules`` (см. отчёт).

        ``org_id=None`` — фильтры и топ правил по всем организациям (гостевой
        обзор демо); проверка владения чатом делается только при известной
        организации.
        """
        catalog = self._rules_catalog()
        filters: list[dict[str, Any]] = []
        if chat_id is not None and org_id is not None:
            owned = await self._fetchval(
                "SELECT 1 FROM chats WHERE chat_id = $1 AND org_id = $2", chat_id, org_id
            )
            if owned is None:
                chat_id = None  # чужой чат: показываем только сводку организации
        if chat_id is not None:
            for row in await self._fetch(
                """
                SELECT detector, enabled, weight, threshold, options_json::text AS options_json
                FROM chat_filters WHERE chat_id = $1 ORDER BY detector
                """,
                chat_id,
            ):
                item = dict(row)
                item["enabled"] = bool(item["enabled"])
                raw = item.pop("options_json", None)
                try:
                    item["options"] = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
                except (TypeError, ValueError):
                    item["options"] = {}
                filters.append(item)
        scope = _org_clause(_Where(), "e.org_id = ?", org_id).add("e.rule_id IS NOT NULL")
        rows = await self._fetch(
            f"""
            SELECT e.rule_id, count(*) AS hits
            FROM events e
            WHERE {scope.sql()}
            GROUP BY e.rule_id ORDER BY hits DESC, e.rule_id LIMIT 40
            """,
            *scope.params,
        )
        top_rules = [{"rule_id": row["rule_id"], "hits": int(row["hits"])} for row in rows]
        for item in top_rules:
            item["catalog"] = catalog.get(str(item["rule_id"]))
        return {
            "chat_id": chat_id,
            "filters": filters,
            "top_rules": top_rules,
            "catalog_size": len(catalog),
        }

    @staticmethod
    def _rules_catalog() -> dict[str, Any]:
        """Метаданные правил из ``rules.json`` (только если файл на месте)."""
        try:
            document = json.loads(_RULES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        raw_rules = document.get("rules", document) if isinstance(document, dict) else document
        catalog: dict[str, Any] = {}
        if isinstance(raw_rules, list):
            for rule in raw_rules:
                if isinstance(rule, dict) and rule.get("id"):
                    catalog[str(rule["id"])] = {
                        "id": rule.get("id"),
                        "category": rule.get("category"),
                        "severity": rule.get("severity"),
                        "score": rule.get("score"),
                    }
        return catalog

    async def link_graph(
        self, *, chat_id: int | None = None, limit: int = 60, org_id: int | None = None
    ) -> dict[str, Any]:
        """Граф «правило -> категория» по последним ``limit`` событиям (keyset не нужен).

        Порядок ``(created_at, id) DESC`` — тот же ключ, что у журнала: индекс
        ``(org_id, created_at DESC, id DESC)`` отдаёт строки уже отсортированными,
        и чтение останавливается на ``limit`` строках вместо скана истории
        ``events`` (``ORDER BY id DESC`` читал PK и фильтровал по ``org_id``).

        ``org_id=None`` — граф по всем организациям (гостевой обзор демо).
        """
        where = _org_clause(_Where(), "e.org_id = ?", org_id)
        if chat_id is not None:
            where.add("e.chat_id = ?", chat_id)
        limit_sql = where.placeholder(_clamp(limit, 1, _MAX_LIMIT))
        rows = await self._fetch(
            f"""
            SELECT e.id, e.findings::text AS findings_json
            FROM events e
            WHERE {where.sql()}
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT {limit_sql}
            """,
            *where.params,
        )
        nodes: dict[str, dict[str, Any]] = {}
        edges: Counter[tuple[str, str]] = Counter()

        def add_node(key: str, kind: str, label: str) -> None:
            nodes.setdefault(key, {"id": key, "type": kind, "label": label, "weight": 0})

        for row in rows:
            for finding in _parse_findings(row.get("findings_json")):
                rule_id = finding.get("rule_id")
                category = finding.get("category")
                if not rule_id or not category:
                    continue
                rule_key = f"rule:{rule_id}"
                cat_key = f"cat:{category}"
                add_node(rule_key, "rule", str(rule_id))
                add_node(cat_key, "category", CATEGORY_LABELS.get(str(category), str(category)))
                nodes[rule_key]["weight"] += 1
                nodes[cat_key]["weight"] += 1
                edges[(rule_key, cat_key)] += 1
        # Порядок рёбер детерминирован: вес по убыванию, затем ключ. Иначе ничьи
        # разрешались бы порядком строк и расходились с эталоном.
        ordered = sorted(edges.items(), key=lambda item: (-item[1], item[0]))
        edge_items = [
            {"source": source, "target": target, "weight": weight}
            for (source, target), weight in ordered
        ]
        return {
            "chat_id": chat_id,
            "sample_size": len(rows),
            "nodes": sorted(nodes.values(), key=lambda node: (-node["weight"], node["id"])),
            "edges": edge_items,
            "node_count": len(nodes),
            "edge_count": len(edge_items),
        }

    # ------------------------------------------------------------ участники --

    async def list_users(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 200,
        cursor: str | None = None,
        org_id: int | None = None,
    ) -> dict[str, Any]:
        """Участники организации: keyset по ``(last_seen, chat_id, user_id) DESC``.

        ``last_seen`` не уникален, поэтому в ключ добавлена PK ``(chat_id, user_id)``
        — иначе страницы на «одинаково свежих» участниках дублировали бы строки.
        Форма строки совпадает с ``db_api.list_users`` (штат + активные меры).
        ``org_id=None`` — участники всех организаций (гостевой обзор демо).
        """
        page_size = _clamp(limit, 1, _MAX_USERS_LIMIT)
        timestamp = now_ts()
        where = _org_clause(
            _Where(), "u.chat_id IN (SELECT c.chat_id FROM chats c WHERE c.org_id = ?)", org_id
        )
        if chat_id is not None:
            where.add("u.chat_id = ?", chat_id)
        keys = _int_keys(cursor, 3)
        if keys is not None:
            where.add("(u.last_seen, u.chat_id, u.user_id) < (?, ?, ?)", keys[0], keys[1], keys[2])
        where.params.append(timestamp)
        ts = f"${len(where.params)}"
        where.params.append(timestamp)
        ts2 = f"${len(where.params)}"
        limit_sql = where.placeholder(page_size + 1)

        rows = await self._fetch(
            f"""
            SELECT u.chat_id, u.user_id, u.username, u.full_name,
                   u.first_seen, u.last_seen, u.joined_at,
                   s.role AS staff_role,
                   (SELECT count(*) FROM warnings w
                     WHERE w.chat_id = u.chat_id AND w.user_id = u.user_id
                       AND w.revoked_at IS NULL
                       AND (w.expires_at IS NULL OR w.expires_at > {ts})) AS warnings_active,
                   (SELECT count(*) FROM punishments p
                     WHERE p.chat_id = u.chat_id AND p.user_id = u.user_id
                       AND p.revoked_at IS NULL AND p.kind IN ('mute', 'ban')
                       AND (p.until IS NULL OR p.until > {ts2})) AS punishments_active
            FROM seen_users u
            LEFT JOIN staff s ON s.chat_id = u.chat_id AND s.user_id = u.user_id
            WHERE {where.sql()}
            ORDER BY u.last_seen DESC, u.chat_id DESC, u.user_id DESC
            LIMIT {limit_sql}
            """,
            *where.params,
        )
        has_more = len(rows) > page_size
        items = _rows(rows[:page_size])
        next_cursor = (
            encode_after([items[-1]["last_seen"], items[-1]["chat_id"], items[-1]["user_id"]])
            if has_more and items
            else None
        )
        total, source = await self._users_total(org_id, chat_id)
        payload = _page(items, next_cursor, total)
        payload["total_source"] = source
        return payload

    async def _users_total(self, org_id: int | None, chat_id: int | None) -> tuple[int, str]:
        """Размер аудитории: сумма ``chat_counters.members_seen`` либо ``COUNT(*)``.

        ``org_id=None`` — сумма по всем организациям (гостевой обзор демо).
        """
        counter = await self._fetchrow("SELECT count(*) AS rows FROM chat_counters")
        if counter and int(counter["rows"]) > 0:
            where = _org_clause(_Where(), "org_id = ?", org_id)
            if chat_id is not None:
                where.add("chat_id = ?", chat_id)
            total = await self._fetchval(
                f"SELECT COALESCE(sum(members_seen), 0) AS n FROM chat_counters "
                f"WHERE {where.sql()}",
                *where.params,
            )
            return int(total or 0), "chat_counters"
        where = _org_clause(
            _Where(), "u.chat_id IN (SELECT c.chat_id FROM chats c WHERE c.org_id = ?)", org_id
        )
        if chat_id is not None:
            where.add("u.chat_id = ?", chat_id)
        total = await self._fetchval(
            f"SELECT count(*) AS n FROM seen_users u WHERE {where.sql()}", *where.params
        )
        return int(total or 0), "count"

    # ------------------------------------------------------------ наказания --

    async def list_punishments(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 100,
        cursor: str | None = None,
        org_id: int | None = None,
    ) -> dict[str, Any]:
        """Реестр наказаний организации: keyset по ``(created_at, id) DESC``.

        ``total`` — ``None``: в схеме нет роллапа «сколько наказаний всего»
        (``chat_counters.punishments_active`` считает только активные), а честный
        ``COUNT(*)`` по истории наказаний противоречит цели keyset-страниц.
        Контракт разрешает ``total=None`` (best effort).
        ``org_id=None`` — наказания всех организаций (гостевой обзор демо).
        """
        page_size = _clamp(limit, 1, _MAX_LIMIT)
        where = _org_clause(_Where(), "p.org_id = ?", org_id)
        if chat_id is not None:
            where.add("p.chat_id = ?", chat_id)
        keys = _int_keys(cursor, 2)
        if keys is not None:
            where.add("(p.created_at, p.id) < (?, ?)", keys[0], keys[1])
        limit_sql = where.placeholder(page_size + 1)
        rows = await self._fetch(
            f"""
            SELECT p.id, p.chat_id, p.user_id, p.kind, p.until, p.source,
                   p.moderator_id, p.reason, p.event_id, p.created_at, p.revoked_at
            FROM punishments p
            WHERE {where.sql()}
            ORDER BY p.created_at DESC, p.id DESC
            LIMIT {limit_sql}
            """,
            *where.params,
        )
        has_more = len(rows) > page_size
        items = _rows(rows[:page_size])
        next_cursor = (
            encode_after([items[-1]["created_at"], items[-1]["id"]]) if has_more and items else None
        )
        payload = _page(items, next_cursor, None)
        payload["total_source"] = None
        return payload
