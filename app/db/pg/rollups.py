"""Роллапы по дням и политика ретеншена для PostgreSQL-стора.

Идея
----
Дашборд не должен считать ``COUNT(*)`` по всей истории ``events``. Дорогая
агрегация выполняется один раз за сутки (``rollup_day``) и складывается в
``stats_daily`` (уникальный ключ ``chat_id, org_id, day, verdict``). Дальше все
экраны читают несколько десятков готовых строк (``read_dashboard``).

Что здесь есть
--------------
* ``rollup_day``       — пересчёт одного дня UTC из ``events`` в ``stats_daily``
  (UPSERT, повторный прогон даёт тот же ``cnt`` — идемпотентно);
* ``backfill_stats``   — тот же пересчёт по диапазону дней;
* ``retention``        — отсечение старых данных: ``DELETE`` по ``events`` и,
  опционально, ``DETACH``/``DROP`` отслуживших партиций;
* ``read_dashboard``   — агрегаты для дашборда из ``stats_daily`` и
  ``chat_counters``, без единого ``COUNT(*)`` по истории.

Границы суток — UTC: ``events.created_at`` хранится в epoch-секундах, поэтому
день — это ``[start, start + 86400)``, где ``start`` — полночь UTC. Та же
арифметика используется в ``web/db_api.py`` (``created_at // 86400``), так что
подписи на графике не съезжают.

Все функции принимают соединение asyncpg (``conn``); всё, что меняет несколько
строк, выполняется в одной транзакции.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app.services.counters import COUNTER_COLUMNS, COUNTER_FIELDS

#: Сколько дней максимум отдаёт дашборд (как ``_clamp(days, 1, 90)`` в web-слое).
MAX_DASHBOARD_DAYS = 90

#: Длина суток в секундах (модель времени проекта — unix epoch UTC).
DAY_SECONDS = 86400

_EPOCH_DATE = dt.date(1970, 1, 1)

#: Границы партиции из ``pg_get_expr(relpartbound, oid)``: числа epoch-секунд.
_PARTITION_BOUND_RE = re.compile(r"FOR VALUES FROM \('?(-?\d+)'?\) TO \('?(-?\d+)'?\)")

#: Безопасное имя таблицы: имена партиций приходят из каталога, но всё равно
#: валидируются — DDL собирается f-string-ом.
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


# ------------------------------------------------------------------ time -----


def day_bounds(day: dt.date) -> tuple[int, int]:
    """Границы суток UTC в epoch-секундах: ``[start, end)``."""
    start = int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())
    return start, start + DAY_SECONDS


def epoch_day(moment: int | float) -> int:
    """Номер суток UTC (``created_at // 86400``), как в ``web/db_api.py``."""
    return int(moment) // DAY_SECONDS


def day_of_epoch_day(number: int) -> dt.date:
    """Дата UTC по номеру суток."""
    return _EPOCH_DATE + dt.timedelta(days=int(number))


def day_label(day: dt.date) -> str:
    """Подпись дня для графика — ``ДД.ММ`` в UTC (как в web-слое)."""
    return day.strftime("%d.%m")


def window_days(days: int) -> int:
    """Прижать окно дашборда к допустимому диапазону."""
    return max(1, min(int(days), MAX_DASHBOARD_DAYS))


# ------------------------------------------------------------------- sql -----

# Пересчёт одного дня: группировка по (chat, org, verdict) внутри диапазона
# суток. org_id берётся из каждого события (денормализован) и входит в ключ,
# поэтому события разных организаций дают разные строки, а NULL — отдельную
# строку «не назначено». UNIQUE NULLS NOT DISTINCT не даёт NULL-строке
# задублироваться при повторном прогоне.
_ROLLUP_DAY_SQL = """
INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt)
SELECT
    e.chat_id,
    e.org_id,
    $1::date,
    e.verdict,
    COUNT(*)::bigint
FROM events e
WHERE e.created_at >= $2::bigint
  AND e.created_at < $3::bigint
  AND ($4::bigint IS NULL OR e.org_id = $4::bigint)
GROUP BY e.chat_id, e.org_id, e.verdict
ON CONFLICT ON CONSTRAINT stats_daily_chat_org_day_verdict_key DO UPDATE SET
    cnt = EXCLUDED.cnt
RETURNING 1
"""

# Самоочистка: строки дня, для которых в events больше нет исходных данных
# (например, после retention или переезда события в другую организацию/день),
# удаляются — иначе ``cnt`` остался бы «вечным». Сверка идёт по тому же
# org-снимку, что и upsert: в org-scoped прогоне удаляются только строки этой
# организации, а NULL-организация сравнивается как отдельное значение.
_PRUNE_DAY_SQL = """
DELETE FROM stats_daily s
WHERE s.day = $1::date
  AND ($4::bigint IS NULL OR s.org_id = $4::bigint)
  AND NOT EXISTS (
      SELECT 1
      FROM events e
      WHERE e.chat_id = s.chat_id
        AND e.org_id IS NOT DISTINCT FROM s.org_id
        AND e.verdict = s.verdict
        AND e.created_at >= $2::bigint
        AND e.created_at < $3::bigint
  )
"""

_PARTITIONS_SQL = """
SELECT c.relname AS name, pg_get_expr(c.relpartbound, c.oid) AS bound
FROM pg_partition_tree('events') AS t
JOIN pg_class AS c ON c.oid = t.relid
WHERE t.level > 0 AND c.relkind = 'r'
ORDER BY c.relname
"""

_DASHBOARD_STATS_SQL = """
SELECT chat_id, org_id, day, verdict, cnt
FROM stats_daily
WHERE day BETWEEN $1::date AND $2::date
  AND ($3::bigint IS NULL OR org_id = $3::bigint)
ORDER BY day, chat_id, verdict
"""

_DASHBOARD_CHATS_SQL = f"""
SELECT {COUNTER_COLUMNS}
FROM chat_counters
WHERE ($1::bigint IS NULL OR org_id = $1::bigint)
ORDER BY chat_id
"""

_CHATS_TOTAL_SQL = """
SELECT
    COUNT(*)::bigint AS chats_total,
    COUNT(*) FILTER (WHERE enabled)::bigint AS chats_enabled
FROM chats
WHERE ($1::bigint IS NULL OR org_id = $1::bigint)
"""


@asynccontextmanager
async def _transaction(conn: Any) -> AsyncIterator[Any]:
    """Выполнить блок в транзакции (пул принимается: берётся соединение)."""
    acquire = getattr(conn, "acquire", None)
    target = conn
    if acquire is not None:
        async with acquire() as pooled:
            async with pooled.transaction():
                yield pooled
        return
    async with target.transaction():
        yield target


# --------------------------------------------------------------- rollups -----


async def rollup_day(
    conn: Any,
    *,
    day: dt.date,
    org_id: int | None = None,
    prune: bool = True,
) -> int:
    """Пересчитать ``stats_daily`` за сутки UTC из ``events``.

    Группировка идёт по ``(chat_id, org_id, verdict)``: события разных
    организаций больше не складываются в одну строку с произвольным
    ``MAX(org_id)``, а ``org_id = NULL`` («не назначено») — отдельный снимок.
    Результат кладётся через ``ON CONFLICT`` по уникальному ключу
    ``(chat_id, org_id, day, verdict)`` с ``NULLS NOT DISTINCT``, поэтому
    повторный прогон за тот же день даёт те же ``cnt`` (идемпотентно) и не
    задваивает числа.

    ``prune`` удаляет строки этого дня, только если для той же комбинации
    ``(chat_id, org_id, verdict)`` не осталось событий. Поэтому переезд
    события в другую организацию или день не оставляет двойного счёта: при
    повторном роллапе исходного дня старая строка исчезает. В org-scoped
    прогоне (``org_id`` задан) upsert и prune касаются только этой
    организации — строки соседних организаций и NULL не трогаются.

    :param conn: соединение (или пул) asyncpg.
    :param day: календарный день UTC.
    :param org_id: считать только события организации (``None`` — все, включая
        не назначенные; ``NULL`` не означает «только NULL»).
    :param prune: удалить строки дня, для которых в ``events`` не осталось данных.
    :return: количество записанных строк ``stats_daily``.
    """
    start, end = day_bounds(day)
    org_param = None if org_id is None else int(org_id)
    async with _transaction(conn) as active:
        rows = await active.fetch(_ROLLUP_DAY_SQL, day, start, end, org_param)
        if prune:
            await active.execute(_PRUNE_DAY_SQL, day, start, end, org_param)
    return len(rows)


async def backfill_stats(conn: Any, *, since: dt.date, until: dt.date) -> int:
    """Пересчитать ``stats_daily`` за диапазон дней включительно.

    Дни обрабатываются по одному: так на длинном бэкфилле не держится одна
    огромная транзакция, а повторный запуск безопасен. Это же свойство
    используется для ограниченной пересборки после миграции ``004``: окно
    можно разбить на куски и продолжать с любого дня.

    :return: суммарное количество строк по всем дням.
    """
    if until < since:
        raise ValueError("until не может быть раньше since")
    total = 0
    current = since
    while current <= until:
        total += await rollup_day(conn, day=current)
        current += dt.timedelta(days=1)
    return total


# ------------------------------------------------------------- retention -----


def _parse_partition_bound(bound: str | None) -> tuple[int, int] | None:
    """Границы партиции из ``relpartbound`` или ``None`` (DEFAULT/нестандарт).

    Возвращает ``(lower, upper)`` в epoch-секундах — в проекте ``events``
    партиционирован по числовому ``created_at``, поэтому границы — числа.
    """
    if not bound:
        return None
    match = _PARTITION_BOUND_RE.search(bound)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


async def _drop_partitions(conn: Any, *, cutoff: int) -> list[str]:
    """Отцепить и удалить партиции, целиком лежащие ниже ``cutoff``.

    Партиция безопасна к удалению, если её верхняя граница ``<= cutoff``:
    ограничение партиции гарантирует, что строк с ``created_at >= cutoff``
    в ней быть не может. Дополнительно строки проверяются запросом — если
    что-то нашлось (руками вставленные данные вне диапазона), партиция
    остаётся, и это попадает в отчёт вызывающему.
    """
    rows = await conn.fetch(_PARTITIONS_SQL)
    dropped: list[str] = []
    for row in rows:
        name = str(row["name"])
        if not _SAFE_IDENT_RE.match(name):
            continue
        bounds = _parse_partition_bound(row["bound"])
        if bounds is None or bounds[1] > cutoff:
            continue
        leftover = await conn.fetchval(
            f'SELECT 1 FROM "{name}" WHERE created_at >= $1::bigint LIMIT 1',
            cutoff,
        )
        if leftover is not None:
            continue
        await conn.execute(f'ALTER TABLE events DETACH PARTITION "{name}"')
        await conn.execute(f'DROP TABLE IF EXISTS "{name}"')
        dropped.append(name)
    return dropped


def _affected_rows(status: str | None, fallback: int = 0) -> int:
    """Достать число затронутых строк из статуса команды asyncpg (``DELETE 12``)."""
    if not status:
        return fallback
    tail = status.strip().rsplit(" ", 1)[-1]
    try:
        return int(tail)
    except ValueError:
        return fallback


async def retention(
    conn: Any,
    *,
    keep_days: int,
    now: float | int | None = None,
    detach_drop: bool = False,
    stats_keep_days: int | None = None,
) -> dict[str, Any]:
    """Отсечь устаревшие данные: строки ``events`` (и, опционально, партиции).

    Порядок работы:

    1. если ``detach_drop`` — сначала ``DETACH``/``DROP`` партиций, целиком
       лежащих ниже порога (быстро: файлы просто исчезают);
    2. затем ``DELETE`` по остаткам (``events_default`` и «недозакрытые» месяцы);
    3. если задан ``stats_keep_days`` — подчистить старые строки ``stats_daily``
       (сам роллап маленький, но и он не должен расти вечно).

    Всё выполняется в одной транзакции: читатель не увидит «полустёртый» день.

    :param keep_days: сколько суток истории хранить (``0`` — не хранить ничего).
    :param now: момент отсчёта (epoch-секунды), по умолчанию «сейчас».
    :param detach_drop: удалять отслужившие партиции целиком, а не построчно.
    :param stats_keep_days: сколько суток хранить ``stats_daily`` (``None`` — вечно).
    :return: ``{"deleted": n, "dropped_partitions": [...], "cutoff": ts, ...}``.
    """
    moment = int(now) if now is not None else int(time.time())
    cutoff = moment - max(0, int(keep_days)) * DAY_SECONDS
    dropped: list[str] = []
    deleted = 0
    stats_deleted = 0
    async with _transaction(conn) as active:
        if detach_drop:
            dropped = await _drop_partitions(active, cutoff=cutoff)
        status = await active.execute(
            "DELETE FROM events WHERE created_at < $1::bigint",
            cutoff,
        )
        deleted = _affected_rows(status)
        if stats_keep_days is not None:
            stats_cutoff_day = day_of_epoch_day(epoch_day(moment - int(stats_keep_days) * 86400))
            stats_status = await active.execute(
                "DELETE FROM stats_daily WHERE day < $1::date",
                stats_cutoff_day,
            )
            stats_deleted = _affected_rows(stats_status)
    return {
        "deleted": deleted,
        "dropped_partitions": dropped,
        "cutoff": cutoff,
        "stats_deleted": stats_deleted,
    }


# ------------------------------------------------------------- dashboard -----


async def read_dashboard(
    conn: Any,
    *,
    org_id: int | None = None,
    days: int = 14,
    now: float | int | None = None,
) -> dict[str, Any]:
    """Агрегаты для «Обзора» без единого ``COUNT(*)`` по истории.

    Источники чисел:

    * ``stats_daily`` — график по дням и раздел вердиктов за окно ``days``;
    * ``chat_counters`` — накопительные KPI (всего событий, блоки, открытый
      карантин, активные варны/наказания, участники, стафф) и таблица чатов;
    * ``chats`` — только количество чатов (крошечная таблица, не история).

    :param conn: соединение (или пул) asyncpg.
    :param org_id: фильтр по организации (``None`` — вся установка).
    :param days: глубина окна для графика и вердиктов (1..90).
    :param now: момент отсчёта, по умолчанию «сейчас».
    :return: словарь с ключами ``kpis``, ``verdicts``, ``daily``, ``chats``.
    """
    moment = int(now) if now is not None else int(time.time())
    days = window_days(days)
    today = epoch_day(moment)
    first = epoch_day(moment - days * DAY_SECONDS)
    first_day = day_of_epoch_day(first)
    last_day = day_of_epoch_day(today)
    org_param = None if org_id is None else int(org_id)

    stats_rows = await conn.fetch(_DASHBOARD_STATS_SQL, first_day, last_day, org_param)
    counters = [dict(row) for row in await conn.fetch(_DASHBOARD_CHATS_SQL, org_param)]
    chats_row = await conn.fetchrow(_CHATS_TOTAL_SQL, org_param)

    verdicts = {"allow": 0, "review": 0, "block": 0}
    buckets: dict[int, dict[str, int]] = {}
    for row in stats_rows:
        verdict = str(row["verdict"])
        count = int(row["cnt"] or 0)
        # DATE -> номер суток UTC (без магии с часовыми поясами).
        number = (row["day"] - _EPOCH_DATE).days
        verdicts[verdict] = verdicts.get(verdict, 0) + count
        bucket = buckets.setdefault(number, {"total": 0, "blocks": 0, "reviews": 0})
        bucket["total"] += count
        if verdict == "block":
            bucket["blocks"] += count
        elif verdict == "review":
            bucket["reviews"] += count

    daily: list[dict[str, Any]] = []
    for number in range(first, today + 1):
        bucket = buckets.get(number, {})
        daily.append(
            {
                "day": number,
                "date": day_label(day_of_epoch_day(number)),
                "total": int(bucket.get("total", 0)),
                "blocks": int(bucket.get("blocks", 0)),
                "reviews": int(bucket.get("reviews", 0)),
            }
        )

    totals = dict.fromkeys(COUNTER_FIELDS, 0)
    for row in counters:
        for name in COUNTER_FIELDS:
            totals[name] += int(row.get(name) or 0)

    chats_window = int(chats_row["chats_total"]) if chats_row is not None else 0
    chats_enabled = int(chats_row["chats_enabled"]) if chats_row is not None else 0
    window_total = sum(verdicts.values())

    return {
        "generated_at": moment,
        "days": days,
        "org_id": org_param,
        "kpis": {
            "events_total": totals.get("events_total", 0),
            "blocks_total": totals.get("blocks_total", 0),
            "reviews_open": totals.get("reviews_open", 0),
            "warnings_active": totals.get("warnings_active", 0),
            "punishments_active": totals.get("punishments_active", 0),
            "members_seen": totals.get("members_seen", 0),
            "staff_count": totals.get("staff_count", 0),
            "chats_total": chats_window,
            "chats_enabled": chats_enabled,
            "events_in_window": window_total,
            "blocks_in_window": verdicts.get("block", 0),
            "reviews_in_window": verdicts.get("review", 0),
            "allow_in_window": verdicts.get("allow", 0),
        },
        "verdicts": {
            "allow": verdicts.get("allow", 0),
            "review": verdicts.get("review", 0),
            "block": verdicts.get("block", 0),
        },
        "daily": daily,
        "chats": counters,
        "sources": {"daily": "stats_daily", "counters": "chat_counters"},
    }


__all__ = [
    "MAX_DASHBOARD_DAYS",
    "backfill_stats",
    "day_bounds",
    "day_label",
    "day_of_epoch_day",
    "epoch_day",
    "read_dashboard",
    "retention",
    "rollup_day",
    "window_days",
]
