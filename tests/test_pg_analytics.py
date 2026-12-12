"""Тесты PostgreSQL-аналитики: гостевой обзор ``org_id=None`` и паритет с SQLite.

Что проверяется
---------------
1. **Глобальный обзор** (``org_id=None``): видны данные всех арендаторов,
   включая чат без организации — ровно как у эталона (``SqliteAnalyticsStore``
   -> ``web.db_api``), на котором живёт демо-сайт для гостя без cookie.
2. **Изоляция арендатора** (``org_id=<A>``): только строки A; ``org_id=0``
   (залогинен, но без организации — так подставляет ``web/app.py``) — пусто.
3. **Паритет с SQLite**: одинаково засеянные бэкенды дают одинаковые страницы,
   агрегаты, график, категории и графы.
4. **Keyset**: обход по ``next_cursor`` до конца без дублей и пропусков;
   мусорный курсор = первая страница (контракт ``app.db.cursor``).
5. ``total``/``total_source``: счётчики и fallback ``count`` дают одно и то же
   число, а ``total_source`` честно говорит, откуда взялся ``total``.
6. Границы: пустая БД, ``org_id=0``, ``limit=0``, огромный ``limit``, ``days``.

Как устроена изоляция
---------------------
Данные засеиваются **один раз на модуль** (детерминированные id и ``created_at``
от фиксированного ``NOW``): аналитика только читает. Тестам, которым нужна
другая БД (пустая, без счётчиков), выдаётся соединение внутри транзакции —
правки видны только этому стору и откатываются в конце теста.

Запуск::

    $env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_p1"
    python -m pytest tests/test_pg_analytics.py -q
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import aiosqlite
import asyncpg
import pytest
import pytest_asyncio

from app.db.cursor import encode_cursor
from app.db.database import connect, init_db
from app.db.pg.analytics import PgAnalyticsStore
from tests import pg_support
from web import db_api

pytestmark = pytest.mark.skipif(
    not pg_support.available(), reason="нет SHIELD_PG_DSN — PG-аналитика не проверяется"
)

#: Фиксированное «сейчас» для окон дашборда (2023-11-14, 22:13 UTC).
NOW = 1_700_000_000
DAY = 86_400

ORG_A = 501
ORG_B = 502

CHAT_A1 = -1001
CHAT_A2 = -1002
CHAT_B1 = -2001
CHAT_FREE = -3001  # чат без организации (``org_id IS NULL``)

SPAM = [{"rule_id": "R1", "category": "spam"}]
SCAM = [{"rule_id": "R2", "category": "scam"}]
FLOOD = [{"rule_id": "R3", "category": "flood"}]

CHATS: tuple[dict[str, Any], ...] = (
    {"chat_id": CHAT_A1, "title": "Alpha", "mode": "auto", "enabled": True, "org_id": ORG_A},
    {"chat_id": CHAT_A2, "title": "Beta", "mode": "review", "enabled": False, "org_id": ORG_A},
    {"chat_id": CHAT_B1, "title": "Gamma", "mode": "review", "enabled": True, "org_id": ORG_B},
    {"chat_id": CHAT_FREE, "title": "NoOrg", "mode": "off", "enabled": True, "org_id": None},
)

#: id, chat_id, verdict, created_at, rule_id, findings, action.
#: Сутки событий: 19675 (пять штук), 19674 (одно), 19672 (одно) — так график
#: дашборда не вырождается в одну точку.
EVENTS: tuple[tuple[int, int, str, int, str | None, list[dict[str, str]], str], ...] = (
    (1, CHAT_A1, "block", NOW - 60, "R1", SPAM, "delete"),
    (2, CHAT_A1, "review", NOW - 120, "R1", SPAM, "review"),
    (3, CHAT_A2, "allow", NOW - DAY - 100, None, [], "none"),
    (4, CHAT_B1, "block", NOW - 240, "R2", SCAM, "delete"),
    (5, CHAT_B1, "review", NOW - 300, "R2", SCAM, "manual:mute"),
    (6, CHAT_FREE, "allow", NOW - 3 * DAY - 50, None, [], "none"),
    (7, CHAT_A1, "review", NOW - 420, "R3", FLOOD, "none"),
)

#: chat_id, user_id, rule_id, reason, created_at, expires_at (``None`` — бессрочно).
WARNINGS: tuple[tuple[Any, ...], ...] = (
    (CHAT_A1, 900, "R1", "spam", NOW - 1000, None),
    (CHAT_A1, 901, "R1", "spam", NOW - 2000, NOW - 100),
    (CHAT_B1, 950, "R2", "scam", NOW - 1500, None),
)

#: id, chat_id, user_id, kind, until, source, moderator_id, reason, event_id,
#: created_at, revoked_at.
PUNISHMENTS: tuple[tuple[Any, ...], ...] = (
    (1, CHAT_A1, 900, "mute", None, "auto", None, "spam", 1, NOW - 1000, None),
    (2, CHAT_B1, 950, "ban", None, "manual", 700, "scam", 4, NOW - 2000, None),
    (3, CHAT_A1, 901, "ban", NOW - 100, "auto", None, "flood", 7, NOW - 3000, None),
)

#: chat_id, user_id, username, full_name, first_seen, last_seen, joined_at.
SEEN_USERS: tuple[tuple[Any, ...], ...] = (
    (CHAT_A1, 900, "u900", "User 900", NOW - 5000, NOW - 100, NOW - 4000),
    (CHAT_A1, 901, "u901", "User 901", NOW - 5000, NOW - 200, None),
    (CHAT_A2, 902, None, "User 902", NOW - 5000, NOW - 300, None),
    (CHAT_B1, 950, "u950", "User 950", NOW - 5000, NOW - 400, NOW - 3000),
    (CHAT_FREE, 990, "u990", "User 990", NOW - 5000, NOW - 500, None),
)

#: chat_id, user_id, role, added_by, created_at.
STAFF: tuple[tuple[Any, ...], ...] = (
    (CHAT_A1, 900, "moderator", 700, NOW - 4000),
    (CHAT_B1, 950, "auditor", 700, NOW - 3000),
)

#: chat_id, detector, enabled, weight, threshold, options.
FILTERS: tuple[tuple[Any, ...], ...] = (
    (CHAT_A1, "flood", True, 1.5, 40, {"window": 10}),
    (CHAT_A1, "links", False, 1.0, None, {}),
)

#: event_id, chat_id, text, created_at.
INCIDENT_TEXTS: tuple[tuple[Any, ...], ...] = (
    (1, CHAT_A1, "spam text", NOW - 60),
    (5, CHAT_B1, "scam text", NOW - 300),
)


def _org_of(chat_id: int) -> int | None:
    """Организация чата (``None`` — чат ещё ни к кому не привязан)."""
    for chat in CHATS:
        if chat["chat_id"] == chat_id:
            return chat["org_id"]
    raise AssertionError(f"неизвестный чат {chat_id}")


def _alive(expires_at: int | None, until: int | None) -> bool:
    """Мера активна: бессрочная (``None``) либо истекает позже ``NOW``."""
    limit = expires_at if until is None else until
    return limit is None or limit > NOW


def _counter_rows() -> list[dict[str, Any]]:
    """``chat_counters``, согласованные с засеянными строками.

    Согласованность — условие паритета: PG берёт KPI из счётчиков, а SQLite-эталон
    считает те же числа сканом таблиц. Активность мер считаем от ``NOW``:
    бессрочное активно и в реальном времени, протухшее протухло в обоих мирах.
    """
    rows: list[dict[str, Any]] = []
    for chat in CHATS:
        chat_id = int(chat["chat_id"])
        mine = [event for event in EVENTS if event[1] == chat_id]
        rows.append(
            {
                "chat_id": chat_id,
                "org_id": chat["org_id"],
                "events_total": len(mine),
                "blocks_total": sum(1 for event in mine if event[2] == "block"),
                "reviews_open": sum(
                    1
                    for event in mine
                    if event[2] == "review" and not event[6].startswith("manual:")
                ),
                "warnings_active": sum(
                    1 for warning in WARNINGS if warning[0] == chat_id and _alive(warning[5], None)
                ),
                "punishments_active": sum(
                    1
                    for punishment in PUNISHMENTS
                    if punishment[1] == chat_id
                    and punishment[3] in ("mute", "ban")
                    and punishment[10] is None
                    and _alive(None, punishment[4])
                ),
                "members_seen": sum(1 for user in SEEN_USERS if user[0] == chat_id),
                "staff_count": sum(1 for member in STAFF if member[0] == chat_id),
                "last_event_at": max((event[3] for event in mine), default=None),
                "updated_at": NOW,
            }
        )
    return rows


def _stats_rows() -> list[tuple[int, int | None, int, str, int]]:
    """``stats_daily`` из тех же событий: суточный роллап как у продакшена."""
    buckets: dict[tuple[int, int, str], int] = {}
    for _id, chat_id, verdict, created_at, *_rest in EVENTS:
        key = (chat_id, created_at // DAY, verdict)
        buckets[key] = buckets.get(key, 0) + 1
    return [
        (chat_id, _org_of(chat_id), day, verdict, count)
        for (chat_id, day, verdict), count in sorted(buckets.items())
    ]


EVENT_FIELDS = (
    "id",
    "chat_id",
    "message_id",
    "user_id",
    "verdict",
    "score",
    "action",
    "rule_id",
    "created_at",
    "findings",
    "categories",
    "category",
    "text",
    "verdict_label",
)
CHAT_FIELDS = (
    "chat_id",
    "title",
    "enabled",
    "mode",
    "org_id",
    "events_total",
    "blocks_total",
    "quarantine_open",
    "warnings_active",
    "punishments_active",
    "staff_count",
    "members_seen",
)
USER_FIELDS = (
    "chat_id",
    "user_id",
    "username",
    "full_name",
    "first_seen",
    "last_seen",
    "joined_at",
    "staff_role",
    "warnings_active",
    "punishments_active",
)
PUNISHMENT_FIELDS = (
    "id",
    "chat_id",
    "user_id",
    "kind",
    "until",
    "source",
    "moderator_id",
    "reason",
    "event_id",
    "created_at",
    "revoked_at",
)
DASH_CHAT_FIELDS = (
    "chat_id",
    "title",
    "enabled",
    "mode",
    "events_total",
    "blocks_total",
    "quarantine_open",
    "staff_count",
    "members_seen",
)


def _view(items: list[dict[str, Any]], fields: tuple[str, ...]) -> list[tuple[Any, ...]]:
    """Строки в сравнимом виде: только поля, которые есть в обоих бэкендах."""
    return [tuple(item[field] for field in fields) for item in items]


async def _reset_pg(conn: Any) -> None:
    """Опустошить таблицы приложения (``DELETE`` дешевле ``TRUNCATE`` под нагрузкой).

    Порядок ``pg_support.RESET_TABLES`` — от зависимых таблиц к родительским,
    поэтому удаление построчно не спотыкается о внешние ключи.
    """
    for table in pg_support.RESET_TABLES:
        await conn.execute(f"DELETE FROM {table}")


async def _seed_pg() -> None:
    """Вычистить БД и засеять детерминированные данные (один раз на модуль)."""
    conn = await asyncpg.connect(pg_support.PG_DSN, timeout=30)
    try:
        await _reset_pg(conn)
        await conn.executemany(
            "INSERT INTO chats (chat_id, title, enabled, mode, org_id, added_by,"
            " created_at, updated_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            [
                (
                    chat["chat_id"],
                    chat["title"],
                    chat["enabled"],
                    chat["mode"],
                    chat["org_id"],
                    700,
                    NOW - 5000,
                    NOW - 5000,
                )
                for chat in CHATS
            ],
        )
        await conn.executemany(
            "INSERT INTO events (id, chat_id, org_id, message_id, user_id, verdict, score,"
            " findings, action, rule_id, created_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11)",
            [
                (
                    event[0],
                    event[1],
                    _org_of(event[1]),
                    5000 + event[0],
                    900 + event[0],
                    event[2],
                    50,
                    json.dumps(event[5]),
                    event[6],
                    event[4],
                    event[3],
                )
                for event in EVENTS
            ],
        )
        await conn.executemany(
            "INSERT INTO chat_counters (chat_id, org_id, events_total, blocks_total,"
            " reviews_open, warnings_active, punishments_active, members_seen, staff_count,"
            " last_event_at, updated_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
            [
                (
                    row["chat_id"],
                    row["org_id"],
                    row["events_total"],
                    row["blocks_total"],
                    row["reviews_open"],
                    row["warnings_active"],
                    row["punishments_active"],
                    row["members_seen"],
                    row["staff_count"],
                    row["last_event_at"],
                    row["updated_at"],
                )
                for row in _counter_rows()
            ],
        )
        await conn.executemany(
            "INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt)"
            " VALUES ($1, $2, DATE '1970-01-01' + $3::int, $4, $5)",
            _stats_rows(),
        )
        await conn.executemany(
            "INSERT INTO warnings (chat_id, org_id, user_id, rule_id, reason, created_at,"
            " expires_at) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            [(row[0], _org_of(row[0]), row[1], row[2], row[3], row[4], row[5]) for row in WARNINGS],
        )
        await conn.executemany(
            "INSERT INTO punishments (id, chat_id, org_id, user_id, kind, until, source,"
            " moderator_id, reason, event_id, created_at, revoked_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
            [
                (
                    row[0],
                    row[1],
                    _org_of(row[1]),
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                )
                for row in PUNISHMENTS
            ],
        )
        await conn.executemany(
            "INSERT INTO seen_users (chat_id, user_id, username, full_name, first_seen,"
            " last_seen, joined_at) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            list(SEEN_USERS),
        )
        await conn.executemany(
            "INSERT INTO staff (chat_id, user_id, role, added_by, created_at)"
            " VALUES ($1, $2, $3, $4, $5)",
            list(STAFF),
        )
        await conn.executemany(
            "INSERT INTO chat_filters (chat_id, detector, enabled, weight, threshold,"
            " options_json) VALUES ($1, $2, $3, $4, $5, $6::jsonb)",
            [(row[0], row[1], row[2], row[3], row[4], json.dumps(row[5])) for row in FILTERS],
        )
        await conn.execute(
            "INSERT INTO chat_rules (chat_id, text, updated_by, updated_at)"
            " VALUES ($1, $2, $3, $4)",
            CHAT_A1,
            "Be nice",
            900,
            NOW - 1000,
        )
        await conn.executemany(
            "INSERT INTO incident_texts (event_id, chat_id, text, created_at)"
            " VALUES ($1, $2, $3, $4)",
            list(INCIDENT_TEXTS),
        )
    finally:
        await conn.close()


async def _clean_pg() -> None:
    """Убрать за собой: после модуля БД снова пуста."""
    conn = await asyncpg.connect(pg_support.PG_DSN, timeout=30)
    try:
        await _reset_pg(conn)
    finally:
        await conn.close()


async def _seed_sqlite(conn: aiosqlite.Connection) -> None:
    """Те же данные в SQLite-эталоне (явные id — паритет по id возможен)."""
    await conn.executemany(
        "INSERT INTO chats (chat_id, title, enabled, mode, org_id, added_by, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                chat["chat_id"],
                chat["title"],
                int(chat["enabled"]),
                chat["mode"],
                chat["org_id"],
                700,
                NOW - 5000,
                NOW - 5000,
            )
            for chat in CHATS
        ],
    )
    await conn.executemany(
        "INSERT INTO events (id, chat_id, message_id, user_id, verdict, score, findings_json,"
        " action, rule_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                event[0],
                event[1],
                5000 + event[0],
                900 + event[0],
                event[2],
                50,
                json.dumps(event[5]),
                event[6],
                event[4],
                event[3],
            )
            for event in EVENTS
        ],
    )
    await conn.executemany(
        "INSERT INTO warnings (chat_id, user_id, rule_id, reason, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(row[0], row[1], row[2], row[3], row[4], row[5]) for row in WARNINGS],
    )
    await conn.executemany(
        "INSERT INTO punishments (id, chat_id, user_id, kind, until, source, moderator_id,"
        " reason, event_id, created_at, revoked_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [tuple(row) for row in PUNISHMENTS],
    )
    await conn.executemany(
        "INSERT INTO seen_users (chat_id, user_id, username, full_name, first_seen, last_seen,"
        " joined_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        list(SEEN_USERS),
    )
    await conn.executemany(
        "INSERT INTO staff (chat_id, user_id, role, added_by, created_at) VALUES (?, ?, ?, ?, ?)",
        list(STAFF),
    )
    await conn.executemany(
        "INSERT INTO chat_filters (chat_id, detector, enabled, weight, threshold, options_json)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(row[0], row[1], int(row[2]), row[3], row[4], json.dumps(row[5])) for row in FILTERS],
    )
    await conn.execute(
        "INSERT INTO chat_rules (chat_id, text, updated_by, updated_at) VALUES (?, ?, ?, ?)",
        (CHAT_A1, "Be nice", 900, NOW - 1000),
    )
    await conn.executemany(
        "INSERT INTO incident_texts (event_id, chat_id, text, created_at) VALUES (?, ?, ?, ?)",
        list(INCIDENT_TEXTS),
    )
    await conn.commit()


# ------------------------------------------------------------------ фикстуры --


@pytest.fixture(scope="module")
def seeded() -> Iterator[None]:
    """Разово засеять PG (данные только читаются, поэтому одного раза хватает).

    Модульная async-фикстура жила бы в другом цикле событий, чем тесты, поэтому
    пул здесь не создаём: засев и уборка идут своим ``asyncio.run``.
    """
    asyncio.run(_seed_pg())
    try:
        yield
    finally:
        asyncio.run(_clean_pg())


@pytest_asyncio.fixture
async def analytics(seeded: None) -> AsyncIterator[PgAnalyticsStore]:
    """Стор на своём пуле (function-scope цикл, как в ``test_pg_moderation``)."""
    pool = await asyncpg.create_pool(
        pg_support.PG_DSN, min_size=1, max_size=2, timeout=30, command_timeout=30
    )
    try:
        yield PgAnalyticsStore(pool)
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def sqlite_conn(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """SQLite-эталон (``web.db_api``) с теми же данными и явными id."""
    conn = await connect(tmp_path / "parity.db")
    try:
        await init_db(conn)
        await _seed_sqlite(conn)
        yield conn
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def empty_sqlite(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Пустая SQLite-БД (только схема) — для сравнения с пустой PG."""
    conn = await connect(tmp_path / "empty.db")
    try:
        await init_db(conn)
        yield conn
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def sandbox(seeded: None) -> AsyncIterator[tuple[Any, PgAnalyticsStore]]:
    """Соединение в транзакции + стор на нём: правки теста откатываются."""
    conn = await asyncpg.connect(pg_support.PG_DSN, timeout=30)
    transaction = conn.transaction()
    await transaction.start()
    try:
        yield conn, PgAnalyticsStore(conn)
    finally:
        await transaction.rollback()
        await conn.close()


# ------------------------------------------------------------ общие хелперы --


async def _walk(
    analytics: PgAnalyticsStore, method: str, key: str, limit: int, **kwargs: Any
) -> list[Any]:
    """Обойти все страницы keyset-метода и вернуть значения ``key`` по порядку."""
    values: list[Any] = []
    cursor: str | None = None
    while True:
        page = await getattr(analytics, method)(limit=limit, cursor=cursor, **kwargs)
        values.extend(item[key] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return values
        assert len(values) < 100, "keyset не сходится: страницы зациклились"


# ------------------------------------------------ гостевой обзор и изоляция --


async def test_global_view_sees_every_tenant(analytics: PgAnalyticsStore) -> None:
    """``org_id=None`` — гостевой обзор: все чаты, включая чат без организации."""
    page = await analytics.list_chats(org_id=None, limit=50)
    assert [chat["chat_id"] for chat in page["items"]] == [
        CHAT_FREE,
        CHAT_B1,
        CHAT_A2,
        CHAT_A1,
    ]
    assert page["total"] == 4
    assert {chat["org_id"] for chat in page["items"]} == {None, ORG_A, ORG_B}


async def test_global_events_come_from_counters(analytics: PgAnalyticsStore) -> None:
    """Журнал гостя — все события, ``total`` из счётчиков, а не ``COUNT(*)``."""
    page = await analytics.list_events(org_id=None, limit=50)
    assert [item["id"] for item in page["items"]] == [1, 2, 4, 5, 7, 3, 6]
    assert page["total"] == 7
    assert page["total_source"] == "chat_counters"


async def test_tenant_isolation_chats(analytics: PgAnalyticsStore) -> None:
    """``org_id=A`` — только чаты A; ``org_id=0`` — пусто (аккаунт без org)."""
    org_a = await analytics.list_chats(org_id=ORG_A, limit=50)
    assert [chat["chat_id"] for chat in org_a["items"]] == [CHAT_A2, CHAT_A1]
    assert org_a["total"] == 2

    org_b = await analytics.list_chats(org_id=ORG_B, limit=50)
    assert [chat["chat_id"] for chat in org_b["items"]] == [CHAT_B1]

    zero = await analytics.list_chats(org_id=0, limit=50)
    assert zero == {"items": [], "next_cursor": None, "total": 0}


async def test_tenant_isolation_events(analytics: PgAnalyticsStore) -> None:
    """События строго по своей организации; ноль не превращается во «все»."""
    org_a = await analytics.list_events(org_id=ORG_A, limit=50)
    assert [item["id"] for item in org_a["items"]] == [1, 2, 7, 3]
    assert org_a["total"] == 4

    org_b = await analytics.list_events(org_id=ORG_B, limit=50)
    assert [item["id"] for item in org_b["items"]] == [4, 5]
    assert org_b["total"] == 2

    zero = await analytics.list_events(org_id=0, limit=50)
    assert zero["items"] == [] and zero["total"] == 0


async def test_org_zero_is_empty_everywhere(analytics: PgAnalyticsStore) -> None:
    """Аккаунт без организации видит пустые экраны, а не общий дашборд."""
    quarantine = await analytics.list_quarantine(org_id=0)
    assert quarantine["items"] == [] and quarantine["open"] == 0

    users = await analytics.list_users(org_id=0)
    assert users["items"] == [] and users["total"] == 0

    punishments = await analytics.list_punishments(org_id=0)
    assert punishments["items"] == []

    rules = await analytics.list_rules(org_id=0)
    assert rules["chat_id"] is None and rules["filters"] == [] and rules["top_rules"] == []

    graph = await analytics.link_graph(org_id=0)
    assert graph["nodes"] == [] and graph["edges"] == []

    dashboard = await analytics.dashboard_stats(days=14, now=NOW, org_id=0)
    assert dashboard["kpis"]["events_total"] == 0
    assert dashboard["chats"] == []
    assert dashboard["verdicts"] == {"allow": 0, "review": 0, "block": 0}


async def test_get_chat_scoping(analytics: PgAnalyticsStore) -> None:
    """Гость читает любой чат, арендатор — только свой, чужой -> ``None``."""
    free = await analytics.get_chat(CHAT_FREE, org_id=None)
    assert free is not None and free["org_id"] is None

    own = await analytics.get_chat(CHAT_A1, org_id=ORG_A)
    assert own is not None and own["org_id"] == ORG_A
    assert [item["detector"] for item in own["filters"]] == ["flood", "links"]
    assert own["rules"] is not None and own["rules"]["text"] == "Be nice"

    assert await analytics.get_chat(CHAT_A1, org_id=ORG_B) is None
    assert await analytics.get_chat(CHAT_A1, org_id=0) is None


async def test_health_reports_counter_events(analytics: PgAnalyticsStore) -> None:
    """Здоровье: ``events`` из счётчиков, а не тяжёлым ``COUNT(*)`` по истории."""
    health = await analytics.get_health()
    assert health["status"] == "ok"
    assert health["tables"]["events"] == 7
    assert health["tables"]["chats"] == 4


# ------------------------------------------------- паритет с SQLite-эталоном --


async def test_parity_list_chats(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Чаты и их счётчики совпадают с эталоном построчно."""
    pg = await analytics.list_chats(now=NOW, org_id=None, limit=50)
    lite = await db_api.list_chats(sqlite_conn, now=NOW, org_id=None)
    assert _view(pg["items"], CHAT_FIELDS) == _view(lite, CHAT_FIELDS)
    assert pg["total"] == len(lite) == 4


async def test_parity_list_events(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Журнал: тот же порядок, те же поля, тот же ``total``."""
    pg = await analytics.list_events(org_id=None, limit=50)
    lite = await db_api.list_events(sqlite_conn, org_id=None, limit=50)
    assert _view(pg["items"], EVENT_FIELDS) == _view(lite["items"], EVENT_FIELDS)
    assert pg["total"] == lite["total"] == 7


async def test_parity_list_events_filters(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Фильтры ``verdict``/``chat_id`` дают те же строки и тот же ``total``."""
    pg = await analytics.list_events(org_id=None, verdict="review", limit=50)
    lite = await db_api.list_events(sqlite_conn, org_id=None, verdict="review", limit=50)
    assert _view(pg["items"], EVENT_FIELDS) == _view(lite["items"], EVENT_FIELDS)
    assert pg["total"] == lite["total"] == 3
    assert pg["total_source"] == "stats_daily"

    pg_chat = await analytics.list_events(org_id=ORG_A, chat_id=CHAT_A1, limit=50)
    lite_chat = await db_api.list_events(sqlite_conn, org_id=ORG_A, chat_id=CHAT_A1, limit=50)
    assert _view(pg_chat["items"], EVENT_FIELDS) == _view(lite_chat["items"], EVENT_FIELDS)
    assert pg_chat["total"] == lite_chat["total"] == 3


async def test_parity_list_quarantine(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Карантин: закрытые вручную (``manual:*``) не попадают, очередь совпадает."""
    pg = await analytics.list_quarantine(org_id=None, limit=50)
    lite = await db_api.list_quarantine(sqlite_conn, org_id=None, limit=50)
    assert _view(pg["items"], EVENT_FIELDS) == _view(lite["items"], EVENT_FIELDS)
    assert [item["id"] for item in pg["items"]] == [2, 7]
    assert pg["open"] == lite["open"] == 2


async def test_parity_list_users(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Участники: штат, активные меры и порядок по свежести совпадают."""
    pg = await analytics.list_users(org_id=None, limit=50)
    lite = await db_api.list_users(sqlite_conn, org_id=None, limit=50)
    assert _view(pg["items"], USER_FIELDS) == _view(lite["items"], USER_FIELDS)
    assert pg["total"] == lite["total"] == 5
    assert pg["total_source"] == "chat_counters"


async def test_parity_list_punishments(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Реестр наказаний совпадает, но ``total`` PG честно ``None`` (см. отчёт)."""
    pg = await analytics.list_punishments(org_id=None, limit=50)
    lite = await db_api.list_punishments(sqlite_conn, org_id=None, limit=50)
    assert _view(pg["items"], PUNISHMENT_FIELDS) == _view(lite["items"], PUNISHMENT_FIELDS)
    assert [item["id"] for item in pg["items"]] == [1, 2, 3]
    assert pg["total"] is None  # роллапа нет, а COUNT(*) по истории — против keyset
    assert lite["total"] == 3  # эталон отдаёт длину страницы


async def test_parity_dashboard_global(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Дашборд гостя: KPI, вердикты, график, категории и чаты — как в эталоне."""
    pg = await analytics.dashboard_stats(days=14, now=NOW, org_id=None)
    lite = await db_api.dashboard_stats(sqlite_conn, days=14, now=NOW, org_id=None)
    assert pg["kpis"] == lite["kpis"]
    assert pg["verdicts"] == lite["verdicts"]
    assert pg["daily"] == lite["daily"]
    assert sorted(pg["categories"], key=lambda item: item["code"]) == sorted(
        lite["categories"], key=lambda item: item["code"]
    )
    assert _view(pg["chats"], DASH_CHAT_FIELDS) == _view(lite["chats"], DASH_CHAT_FIELDS)


async def test_parity_dashboard_tenant(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Дашборд арендатора A: те же числа, только про свои чаты."""
    pg = await analytics.dashboard_stats(days=14, now=NOW, org_id=ORG_A)
    lite = await db_api.dashboard_stats(sqlite_conn, days=14, now=NOW, org_id=ORG_A)
    assert pg["kpis"] == lite["kpis"]
    assert pg["kpis"]["events_total"] == 4
    assert pg["kpis"]["chats_total"] == 2
    assert pg["kpis"]["chats_enabled"] == 1
    assert pg["verdicts"] == lite["verdicts"]
    assert pg["daily"] == lite["daily"]
    assert pg["categories"] == lite["categories"]


async def test_parity_list_rules(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Фильтры чата и топ сработавших правил совпадают."""
    pg = await analytics.list_rules(chat_id=CHAT_A1, org_id=None)
    lite = await db_api.list_rules(sqlite_conn, chat_id=CHAT_A1, org_id=None)
    assert pg["filters"] == lite["filters"]
    assert pg["top_rules"] == lite["top_rules"]
    assert pg["catalog_size"] == lite["catalog_size"]
    assert [item["rule_id"] for item in pg["top_rules"]] == ["R1", "R2", "R3"]


async def test_parity_list_rules_foreign_chat(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Чужой чат не раскрывает фильтры: остаётся сводка организации."""
    pg = await analytics.list_rules(chat_id=CHAT_B1, org_id=ORG_A)
    lite = await db_api.list_rules(sqlite_conn, chat_id=CHAT_B1, org_id=ORG_A)
    assert pg["chat_id"] is None and pg["filters"] == []
    assert pg["top_rules"] == lite["top_rules"]


async def test_parity_link_graph(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """Граф «правило -> категория»: те же узлы, рёбра и веса."""
    pg = await analytics.link_graph(org_id=None, limit=60)
    lite = await db_api.link_graph(sqlite_conn, org_id=None, limit=60)
    assert pg["nodes"] == lite["nodes"]
    assert pg["edges"] == lite["edges"]
    assert pg["node_count"] == lite["node_count"] == 6
    assert pg["edge_count"] == lite["edge_count"] == 3


# ------------------------------------------------------------------ keyset --


async def test_keyset_events_pages_have_no_dups(analytics: PgAnalyticsStore) -> None:
    """Обход журнала по курсору: без дублей и пропусков при любом ``limit``."""
    expected = [1, 2, 4, 5, 7, 3, 6]
    for limit in (1, 2, 3):
        assert await _walk(analytics, "list_events", "id", limit) == expected


async def test_keyset_chats_pages(analytics: PgAnalyticsStore) -> None:
    """Чаты листаются по возрастанию ``chat_id``, фильтр организации не мешает."""
    assert await _walk(analytics, "list_chats", "chat_id", 2) == [
        CHAT_FREE,
        CHAT_B1,
        CHAT_A2,
        CHAT_A1,
    ]
    assert await _walk(analytics, "list_chats", "chat_id", 2, org_id=ORG_A) == [
        CHAT_A2,
        CHAT_A1,
    ]


async def test_keyset_users_pages(analytics: PgAnalyticsStore) -> None:
    """Участники: страницы складываются в тот же порядок, что одна большая."""
    full = await analytics.list_users(org_id=None, limit=50)
    walked = await _walk(analytics, "list_users", "user_id", 2)
    assert walked == [item["user_id"] for item in full["items"]]
    assert walked == [900, 901, 902, 950, 990]


async def test_keyset_punishments_pages(analytics: PgAnalyticsStore) -> None:
    """Наказания листаются по ``(created_at, id) DESC`` без дублей."""
    assert await _walk(analytics, "list_punishments", "id", 1) == [1, 2, 3]


async def test_garbage_cursor_is_first_page(analytics: PgAnalyticsStore) -> None:
    """Мусорный курсор — не ошибка, а первая страница (контракт ``cursor``)."""
    first = await analytics.list_events(org_id=None, limit=2)
    for cursor in ("", "не-курсор", encode_cursor({"k": ["x", "y"]}), encode_cursor([1, 2])):
        page = await analytics.list_events(org_id=None, limit=2, cursor=cursor)
        assert page["items"] == first["items"]
        assert page["next_cursor"] == first["next_cursor"]


# ------------------------------------------- счётчики, долги и границы -----


async def test_quarantine_open_is_queue_size(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """``open`` — реальная очередь, а не длина страницы (как у эталона)."""
    pg = await analytics.list_quarantine(org_id=None, limit=1)
    lite = await db_api.list_quarantine(sqlite_conn, org_id=None, limit=1)
    assert len(pg["items"]) == 1 and pg["next_cursor"] is not None
    assert pg["open"] == 2
    assert lite["open"] == 1  # известный долг эталона: длина страницы


async def test_rule_filter_does_not_narrow_total(
    analytics: PgAnalyticsStore, sqlite_conn: aiosqlite.Connection
) -> None:
    """``total`` не учитывает ``rule_id``: роллапа «правило -> счётчик» нет."""
    pg = await analytics.list_events(org_id=None, rule_id="R1", limit=50)
    lite = await db_api.list_events(sqlite_conn, org_id=None, rule_id="R1", limit=50)
    assert [item["id"] for item in pg["items"]] == [1, 2]
    assert lite["total"] == 2
    assert pg["total"] == 7  # известный долг: total считается по чату, не по правилу


async def test_total_agrees_with_page_count(analytics: PgAnalyticsStore) -> None:
    """Счётчики и реальные страницы не расходятся (кроме задокументированных)."""
    by_chat = await analytics.list_events(org_id=None, chat_id=CHAT_A1, limit=50)
    assert by_chat["total"] == len(by_chat["items"]) == 3

    blocks = await analytics.list_events(org_id=ORG_A, verdict="block", limit=50)
    assert blocks["total"] == len(blocks["items"]) == 1

    allows = await analytics.list_events(org_id=None, verdict="allow", limit=50)
    assert allows["total"] == len(allows["items"]) == 2

    users = await analytics.list_users(org_id=None, chat_id=CHAT_A1, limit=50)
    assert users["total"] == len(users["items"]) == 2


async def test_limits_and_windows_are_clamped(analytics: PgAnalyticsStore) -> None:
    """Мусорные ``limit``/``days`` зажимаются в допустимый диапазон."""
    assert len((await analytics.list_chats(org_id=None, limit=0))["items"]) == 1
    assert len((await analytics.list_events(org_id=None, limit=10**6))["items"]) == 7
    assert len((await analytics.list_punishments(org_id=None, limit=0))["items"]) == 1
    assert len((await analytics.list_users(org_id=None, limit=0))["items"]) == 1
    assert (await analytics.dashboard_stats(days=0, now=NOW, org_id=None))["days"] == 1
    assert (await analytics.dashboard_stats(days=1000, now=NOW, org_id=None))["days"] == 90


async def test_total_fallback_without_counters(
    sandbox: tuple[Any, PgAnalyticsStore], sqlite_conn: aiosqlite.Connection
) -> None:
    """Без роллапов ``total`` берётся из ``COUNT(*)`` и совпадает с эталоном."""
    conn, store = sandbox
    await conn.execute("DELETE FROM chat_counters")
    await conn.execute("DELETE FROM stats_daily")

    events = await store.list_events(org_id=None, limit=50)
    assert events["total_source"] == "count"
    assert events["total"] == 7

    quarantine = await store.list_quarantine(org_id=None, limit=50)
    assert quarantine["total_source"] == "count"
    assert quarantine["open"] == 2

    users = await store.list_users(org_id=None, limit=50)
    assert users["total_source"] == "count"
    assert users["total"] == 5

    pg = await store.dashboard_stats(days=14, now=NOW, org_id=None)
    lite = await db_api.dashboard_stats(sqlite_conn, days=14, now=NOW, org_id=None)
    assert pg["total_source"] == "count"
    assert pg["kpis"] == lite["kpis"]
    assert pg["verdicts"] == lite["verdicts"]
    assert pg["daily"] == lite["daily"]


async def test_empty_database_matches_sqlite(
    sandbox: tuple[Any, PgAnalyticsStore], empty_sqlite: aiosqlite.Connection
) -> None:
    """Пустая PG-БД отдаёт те же пустые экраны, что и пустая SQLite."""
    conn, store = sandbox
    for table in pg_support.RESET_TABLES:
        await conn.execute(f"DELETE FROM {table}")

    chats = await store.list_chats(org_id=None, limit=50)
    assert chats == {"items": [], "next_cursor": None, "total": 0}

    events = await store.list_events(org_id=None, limit=50)
    assert events["items"] == []
    assert events["total"] == 0 and events["total_source"] == "count"

    quarantine = await store.list_quarantine(org_id=None)
    assert quarantine["items"] == [] and quarantine["open"] == 0

    users = await store.list_users(org_id=None)
    assert users["items"] == [] and users["total"] == 0

    pg = await store.dashboard_stats(days=14, now=NOW, org_id=None)
    lite = await db_api.dashboard_stats(empty_sqlite, days=14, now=NOW, org_id=None)
    assert pg["kpis"] == lite["kpis"]
    assert pg["verdicts"] == lite["verdicts"]
    assert pg["daily"] == lite["daily"]
    assert pg["categories"] == lite["categories"] == []
    assert pg["chats"] == lite["chats"] == []
