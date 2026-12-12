"""Тесты формы запросов и планов горячих read-запросов PG-аналитики (T4).

Зачем этот модуль
-----------------
``tests/test_pg_analytics.py`` проверяет **паритет и контракт** (что именно
вернулось). Здесь проверяется то, что паритетом не ловится — **как** эти ответы
добываются: окно по ``created_at``, порядок ``ORDER BY`` под ключ индекса и
отсутствие сканов истории ``events``. Регрессия в этих местах не меняет JSON на
маленьком сиде, но превращает запрос в скан всей партиционированной таблицы на
реальном объёме.

Что проверяется
---------------
1. **Ключ сортировки журнала** — ``list_events`` заказывает строки ровно тем
   ключом, который лежит в индексе (``created_at DESC, id DESC``), а не одним
   ``id DESC``: иначе PostgreSQL добавляет ``Incremental Sort`` по tie-breaker-у.
2. **Keyset-предикат сравнивает кортеж** ``(created_at, id) < ($n, $m)``, а не
   два независимых условия — иначе после первой страницы появляется Sort.
3. **Граф «правило -> категория»** читает последние события тем же ключом, а не
   ``ORDER BY id DESC`` (это был скан по PK с фильтром по ``org_id``).
4. **Категории считаются в PostgreSQL** (``jsonb_array_elements`` + ``GROUP BY``)
   в окне 7 суток: наружу уходит по строке на категорию, а не мегабайты
   ``findings``; окно гарантирует pruning партиций.
5. **Pruning партиций** (живой PG + ``EXPLAIN``): окно 7 суток отсекает
   месячную партицию в прошлом (``events_default`` предикатом не отсекается —
   у catch-all партиции нет границ, и это честно записано в отчёте).
6. **Дашборд** берёт суточные суммы из ``stats_daily`` (``total_source =
   "stats_daily"``), а не считает окно ``COUNT(*)`` по ``events``.

Как устроено
------------
Проверки 1–4 не требуют базы: стор-«рекордер» запоминает отправленный SQL и
ничего не исполняет. Проверки 5–6 идут на живом PG из ``SHIELD_PG_DSN`` и
скипаются, если DSN не задан; данные (2 чата, ~5 тыс. свежих событий и немного
старых в ``events_default``) засеиваются один раз на модуль и удаляются после.
Тест pruning-а на время создаёт месячную партицию ``events_2024_01`` и удаляет
её в ``finally`` — только в своей БД из ``SHIELD_PG_DSN``.

Запуск::

    $env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_t4"
    python -m pytest tests/test_pg_analytics_plans.py -q
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from app.db.cursor import encode_after
from app.db.pg.analytics import PgAnalyticsStore
from tests import pg_support

needs_pg = pytest.mark.skipif(
    not pg_support.available(), reason="нет SHIELD_PG_DSN — планы PG не проверяются"
)

#: Организация и чаты этого модуля (отдельные от других тестов, чтобы уборка
#: по ``chat_id`` не задевала чужие строки).
ORG = 9901
CHAT_A = -9901
CHAT_B = -9902
CHATS = (CHAT_A, CHAT_B)

#: Месячная партиция в прошлом: на ней проверяется pruning по окну 7 суток.
#: ``events_default`` для этой проверки не годится — у catch-all партиции нет
#: границ диапазона, поэтому предикат по ``created_at`` её не отсекает.
OLD_PARTITION = "events_2024_01"
OLD_PARTITION_FROM = 1_704_067_200  # 2024-01-01T00:00:00Z
OLD_PARTITION_TO = 1_706_745_600  # 2024-02-01T00:00:00Z

#: Сколько свежих событий засеять: достаточно, чтобы планировщик предпочёл
#: индекс скану (на трёх строках ``EXPLAIN`` ничего не показывает).
FRESH_EVENTS = 5_000
OLD_EVENTS = 200
DAY = 86_400


# ------------------------------------------------------------------ рекордер --


class _RecordingStore(PgAnalyticsStore):
    """Стор, который запоминает SQL/параметры и (опционально) исполняет их.

    Нужен, чтобы проверять **текст** запроса, который реально уходит в БД, а не
    копию того же SQL в тесте: копия разъезжается с кодом молча.
    """

    def __init__(self, conn: Any = None) -> None:
        super().__init__(conn)
        self._conn = conn
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def _fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        if self._conn is None:
            return []
        return [dict(record) for record in await self._conn.fetch(sql, *params)]

    def sql_for(self, needle: str) -> tuple[str, tuple[Any, ...]]:
        """Последний запрос, в тексте которого есть ``needle``."""
        for sql, params in reversed(self.calls):
            if needle in sql:
                return sql, params
        sent = [sql.strip()[:60] for sql, _ in self.calls]
        raise AssertionError(f"запрос с {needle!r} не отправлялся; были: {sent}")


def _flat(sql: str) -> str:
    """SQL одной строкой: отступы в тексте запроса не должны ломать проверки."""
    return " ".join(sql.split())


# --------------------------------------------------- форма запросов (без БД) --


async def test_list_events_orders_by_created_at_and_id() -> None:
    """Журнал сортируется ключом ``(created_at, id) DESC`` — под индекс, без Sort."""
    store = _RecordingStore()
    await store.list_events(org_id=ORG, limit=10)
    sql = _flat(store.sql_for("LEFT JOIN incident_texts")[0])
    assert "ORDER BY e.created_at DESC, e.id DESC" in sql
    # Старый (дорогой) вариант: один tie-breaker без ведущей колонки.
    assert "ORDER BY e.id DESC" not in sql


async def test_list_events_keyset_predicate_is_tuple_compare() -> None:
    """Курсор — сравнение кортежем: обе колонки остаются sargable для индекса."""
    store = _RecordingStore()
    cursor = encode_after([1_700_000_000, 4_242])
    await store.list_events(org_id=ORG, limit=10, cursor=cursor)
    sql, params = store.sql_for("LEFT JOIN incident_texts")
    flat = _flat(sql)
    assert "(e.created_at, e.id) < ($" in flat
    assert 1_700_000_000 in params and 4_242 in params


async def test_link_graph_orders_like_journal() -> None:
    """Граф читает последние события тем же ключом, что и журнал."""
    store = _RecordingStore()
    await store.link_graph(org_id=ORG, limit=60)
    sql = _flat(store.sql_for("FROM events e")[0])
    assert "ORDER BY e.created_at DESC, e.id DESC" in sql
    assert "ORDER BY e.id DESC" not in sql


async def test_categories_aggregate_in_sql_within_week_window() -> None:
    """Категории группируются в PostgreSQL в окне 7 суток, а не считаются в Python.

    Проверяем три вещи сразу: агрегат в SQL (``jsonb_array_elements``), наличие
    оконного предиката по ``created_at`` (pruning партиций) и отсутствие выдачи
    ``findings`` целыми строками наружу (``findings::text`` в этом запросе нет).
    """
    now = 1_700_000_000
    store = _RecordingStore()
    await store.dashboard_stats(org_id=ORG, days=14, now=now)
    sql, params = store.sql_for("jsonb_array_elements")
    flat = _flat(sql)
    assert "GROUP BY 1" in flat
    assert "e.created_at >=" in flat
    assert now - 7 * DAY in params
    assert "findings::text" not in flat


async def test_dashboard_categories_keep_parity_shape() -> None:
    """Агрегат в SQL не меняет форму ответа: те же ключи и порядок по убыванию."""
    now = 1_700_000_000

    class _Categories(_RecordingStore):
        async def _fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
            self.calls.append((sql, params))
            if "jsonb_array_elements" in sql:
                return [
                    {"category": "SPAM", "cnt": 6},
                    {"category": "SCAM", "cnt": 3},
                    {"category": "FLOOD", "cnt": 1},
                ]
            return []

    store = _Categories()
    payload = await store.dashboard_stats(org_id=ORG, days=7, now=now)
    assert [item["code"] for item in payload["categories"]] == ["SPAM", "SCAM", "FLOOD"]
    assert [item["count"] for item in payload["categories"]] == [6, 3, 1]
    # pct считается от суммы найденных вхождений: 6 + 3 + 1 = 10.
    assert [item["pct"] for item in payload["categories"]] == [60, 30, 10]
    assert payload["categories"][0]["label"] == "Спам и реклама"


# ------------------------------------------- планы на живом PG (EXPLAIN) -----


async def _prepare() -> None:
    """Накатить схему (если её нет) и засеять данные модуля."""
    from app.db.pg.store import open_pg_bundle

    bundle = await open_pg_bundle(pg_support.PG_DSN, pool_size=1)
    await bundle.close()

    conn = await asyncpg.connect(pg_support.PG_DSN, timeout=60)
    try:
        await _clean(conn)
        await _seed(conn)
        await conn.execute("ANALYZE")
    finally:
        await conn.close()


async def _clean(conn: Any) -> None:
    """Убрать строки этого модуля (DELETE: TRUNCATE на общей БД запрещён)."""
    for table in ("stats_daily", "chat_counters", "seen_users", "staff", "warnings", "punishments"):
        await conn.execute(f"DELETE FROM {table} WHERE chat_id = ANY($1::bigint[])", list(CHATS))
    await conn.execute("DELETE FROM events WHERE chat_id = ANY($1::bigint[])", list(CHATS))
    await conn.execute("DELETE FROM chats WHERE chat_id = ANY($1::bigint[])", list(CHATS))


async def _seed(conn: Any) -> None:
    """4 чата, ~5 тыс. свежих событий и старая история в ``events_default``."""
    now = int(time.time())
    await conn.execute(
        "INSERT INTO chats (chat_id, title, enabled, mode, org_id, created_at, updated_at)"
        " SELECT g, 'План ' || g, true, 'auto', $1, $2, $2 FROM unnest($3::bigint[]) AS g",
        ORG,
        now,
        list(CHATS),
    )
    # Свежие события (внутри текущей месячной партиции).
    await conn.execute(
        """
        INSERT INTO events (id, chat_id, org_id, message_id, user_id, verdict, score,
                            findings, action, rule_id, created_at)
        SELECT 900000 + g,
               CASE WHEN g % 2 = 0 THEN $1::bigint ELSE $2::bigint END,
               $3,
               g,
               5000 + g % 50,
               CASE WHEN g % 5 = 0 THEN 'block' WHEN g % 3 = 0 THEN 'review' ELSE 'allow' END,
               50,
               CASE WHEN g % 3 = 0 THEN '[]'::jsonb ELSE
                    jsonb_build_array(jsonb_build_object(
                        'rule_id', 'R' || (g % 4), 'category', 'SPAM', 'score', 50))
               END,
               'none',
               'R' || (g % 4),
               $4 - (g % 200) * 900
        FROM generate_series(1, $5) AS g
        """,
        CHAT_A,
        CHAT_B,
        ORG,
        now,
        FRESH_EVENTS,
    )
    # Старая история: попадает в catch-all ``events_default`` и не должна читаться.
    await conn.execute(
        """
        INSERT INTO events (id, chat_id, org_id, message_id, user_id, verdict, score,
                            findings, action, rule_id, created_at)
        SELECT 950000 + g, $1, $2, g, 7000 + g, 'block', 80,
               jsonb_build_array(jsonb_build_object('rule_id', 'R1', 'category', 'SCAM')),
               'delete', 'R1', $3 - g * 60
        FROM generate_series(1, $4) AS g
        """,
        CHAT_A,
        ORG,
        now - 400 * DAY,
        OLD_EVENTS,
    )
    # Суточный роллап: дашборд должен брать числа отсюда, а не из events.
    await conn.execute(
        """
        INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt)
        SELECT c, $1, d, v, 10
        FROM unnest($2::bigint[]) AS c
        CROSS JOIN (VALUES (CURRENT_DATE), (CURRENT_DATE - 1)) AS days(d)
        CROSS JOIN (VALUES ('allow'), ('review'), ('block')) AS verdicts(v)
        """,
        ORG,
        list(CHATS),
    )


def _iter_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Все узлы плана (рекурсивно, включая ``Append``/``Subplans``)."""
    yield node
    for child in node.get("Plans") or ():
        yield from _iter_nodes(child)


async def _explain(conn: Any, sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
    """``EXPLAIN (ANALYZE, FORMAT JSON)`` -> корневой узел плана."""
    document = await conn.fetchval(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", *params)
    if isinstance(document, str):
        document = json.loads(document)
    root = document[0] if isinstance(document, list) else document
    return root["Plan"]


@pytest.fixture(scope="module")
def seeded() -> Iterator[None]:
    """Разовый засев: модульная async-фикстура жила бы в другом цикле событий."""
    asyncio.run(_prepare())
    try:
        yield
    finally:
        asyncio.run(_cleanup())


async def _cleanup() -> None:
    conn = await asyncpg.connect(pg_support.PG_DSN, timeout=60)
    try:
        await _clean(conn)
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def conn(seeded: None) -> AsyncIterator[Any]:
    """Соединение этого цикла событий (пул здесь не нужен)."""
    connection = await asyncpg.connect(pg_support.PG_DSN, timeout=60)
    try:
        yield connection
    finally:
        await connection.close()


@needs_pg
async def test_window_prunes_past_month_partition(conn: Any) -> None:
    """Окно 7 суток отсекает месячную партицию в прошлом: история не читается.

    ``events_default`` предикатом по ``created_at`` отсечь нельзя — у catch-all
    партиции нет границ диапазона, поэтому проверка идёт на настоящей месячной
    партиции. Её создаём на время теста (только своя БД) и удаляем в ``finally``;
    если из запроса убрать ``created_at >= week_start``, партиция попадёт в план.
    """
    store = _RecordingStore(conn)
    await store.dashboard_stats(org_id=ORG, days=14)
    sql, params = store.sql_for("jsonb_array_elements")

    await conn.execute(
        f"CREATE TABLE IF NOT EXISTS {OLD_PARTITION} PARTITION OF events"
        f" FOR VALUES FROM ({OLD_PARTITION_FROM}) TO ({OLD_PARTITION_TO})"
    )
    try:
        await conn.execute(
            """
            INSERT INTO events (id, chat_id, org_id, message_id, user_id, verdict, score,
                                findings, action, rule_id, created_at)
            VALUES (970001, $1, $2, 1, 1, 'block', 90,
                    jsonb_build_array(jsonb_build_object('rule_id', 'R1', 'category', 'SPAM')),
                    'delete', 'R1', $3)
            """,
            CHAT_A,
            ORG,
            OLD_PARTITION_FROM + 3600,
        )
        plan = await _explain(conn, sql, params)
        relations = {
            str(node["Relation Name"]) for node in _iter_nodes(plan) if node.get("Relation Name")
        }
        assert relations, "план не читает ни одной таблицы — проверка бессмысленна"
        assert OLD_PARTITION not in relations, (
            f"окно не отсекло прошлую партицию: {sorted(relations)}"
        )
    finally:
        await conn.execute(f"DROP TABLE IF EXISTS {OLD_PARTITION}")


@needs_pg
async def test_dashboard_daily_comes_from_rollup(conn: Any) -> None:
    """Суточный график берётся из роллапа ``stats_daily``, а не из ``events``.

    Проверяется поведение, а не форма плана: на нескольких строках ``stats_daily``
    Seq Scan — нормальный выбор планировщика, а вот уход дашборда в подсчёт окна
    по ``events`` (fallback при пустом роллапе) — регрессия.
    """
    store = _RecordingStore(conn)
    payload = await store.dashboard_stats(org_id=ORG, days=14)
    assert payload["total_source"] == "stats_daily", "дашборд ушёл в COUNT(*) по events"
    assert payload["kpis"]["events_total"] > 0, "роллап не прочитан — KPI пустые"
    fallback = [sql for sql, _ in store.calls if "e.created_at / 86400" in sql]
    assert not fallback, "дашборд считал окно по events вместо stats_daily"
