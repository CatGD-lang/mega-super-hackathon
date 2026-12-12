"""Тесты счётчиков (``app/services/counters.py``) и роллапов (``app/db/pg/rollups.py``).

Как это устроено:

* первая половина — чистые юнит-тесты над словарями: ``CounterDelta``,
  ``apply_delta``, ``delta_for_event``/``delta_for_review_closed``. Им не нужен
  ни драйвер, ни сервер, поэтому они идут всегда;
* вторая половина — PostgreSQL-тесты: ``bump`` (атомарный UPSERT),
  ``read_counters*``, ``rollup_day``/``backfill_stats``, ``retention``,
  ``read_dashboard``. Без ``SHIELD_PG_DSN`` они скипаются;
* схема ``db/pg/schema.sql`` накатывается один раз за сессию (она идемпотентна),
  на каждый тест — свежий пул и вычищенные таблицы (``RESET_TABLES``);
* «горячий путь» дашборда проверяется структурно: соединение оборачивается в
  ``RecordingConn``, который записывает SQL, а затем каждый записанный запрос
  прогоняется через ``EXPLAIN`` — в планах не должно быть таблицы ``events``.

Запуск::

    $env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_p2"
    python -m pytest tests/test_counters_rollups.py -q
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.db.pg.migrate import MIGRATIONS_DIR
from app.db.pg.rollups import (
    MAX_DASHBOARD_DAYS,
    backfill_stats,
    day_bounds,
    day_label,
    day_of_epoch_day,
    epoch_day,
    read_dashboard,
    retention,
    rollup_day,
    window_days,
)
from app.db.schema.versions import apply_registry, load_migrations
from app.services.counters import (
    COUNTER_FIELDS,
    CounterDelta,
    apply_delta,
    bump,
    delta_for_event,
    delta_for_review_closed,
    read_counters,
    read_counters_bulk,
    zero_counters,
)
from tests.pg_support import PG_DSN
from tests.pg_support import available as pg_available

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "pg" / "schema.sql"

#: Таблицы, которые трогают тесты файла. Чистятся ``DELETE`` (см. ``_reset``).
CLEAN_TABLES: tuple[str, ...] = ("events", "chat_counters", "stats_daily", "chats")

#: Детерминированное «сейчас»: 2023-11-14T22:13:20Z (сутки UTC — 14 ноября).
NOW = 1_700_000_000
CHAT = -1001
CHAT_B = -1002
CHAT_C = -1003
ORG = 501
ORG_B = 502
USER = 7001

requires_pg = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

#: Один event loop на весь модуль: пул соединений создаётся один раз, а не на
#: каждый тест (подключение к серверу на этом стенде стоит секунды).
pytestmark = pytest.mark.asyncio(loop_scope="session")


# --------------------------------------------------------------- обвязка -----


async def _apply_schema() -> None:
    """Накатить ``db/pg/schema.sql`` и версионные миграции (идемпотентно).

    Одна только базовая схема недостаточна: legacy-база может хранить старую
    сетку ``stats_daily`` без организации. ``apply_registry`` доводит её до
    текущей версии так же, как ``migrate()`` в приложении.
    """
    import asyncpg

    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn = await asyncpg.connect(PG_DSN, timeout=30)
    try:
        await asyncio.wait_for(conn.execute(sql), timeout=180)
        await apply_registry(conn, load_migrations(MIGRATIONS_DIR))
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def pg_schema() -> Iterator[None]:
    """Схема накатывается один раз за сессию, в отдельном (не тестовом) цикле."""
    if not pg_available():
        pytest.skip("SHIELD_PG_DSN не задан")
    asyncio.run(_apply_schema())
    yield


async def _reset(pool: Any) -> None:
    """Вычистить таблицы теста (``DELETE``, а не ``TRUNCATE``).

    На этом стенде ``TRUNCATE`` непредсказуемо медленный: каталог PostgreSQL
    лежит на диске ``O:``, и каждая команда пересоздаёт relfilenode — от 12 до
    224 секунд на прогон (замерено). ``DELETE`` по пустым/маленьким таблицам —
    единицы миллисекунд, а изоляция тестов та же.
    """
    for table in CLEAN_TABLES:
        await pool.execute(f"DELETE FROM {table}")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _pool(pg_schema: None) -> AsyncIterator[Any]:
    """Пул на всю сессию: подключение к серверу на этом стенде дорогое.

    ``open_pool`` не даёт задать ``timeout`` подключения (по умолчанию 60 с), а
    первый коннект после холодного старта сервера в него не укладывается —
    поэтому пул создаётся напрямую, с запасом по таймаутам.
    """
    import asyncpg

    opened = await asyncpg.create_pool(
        PG_DSN, min_size=1, max_size=8, timeout=180, command_timeout=120
    )
    try:
        yield opened
    finally:
        await opened.close()


@pytest_asyncio.fixture(loop_scope="session")
async def pool(_pool: Any) -> AsyncIterator[Any]:
    """Общий пул + чистые таблицы до и после каждого теста."""
    await _reset(_pool)
    try:
        yield _pool
    finally:
        await _reset(_pool)


class RecordingConn:
    """Прокси над соединением asyncpg: запоминает SQL, остальное делегирует.

    Нужен, чтобы проверять «сколько запросов» и «какие таблицы читаются» без
    подмены драйвера: у объекта нет ``acquire``, поэтому ``_acquire``/``_transaction``
    из продакшн-кода видят «уже соединение» и работают как обычно.
    """

    def __init__(self, conn: Any, log: list[tuple[str, tuple[Any, ...]]]) -> None:
        self._conn = conn
        self._log = log

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def fetch(self, sql: str, *args: Any) -> Any:
        self._log.append((sql, args))
        return await self._conn.fetch(sql, *args)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self._log.append((sql, args))
        return await self._conn.fetchrow(sql, *args)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self._log.append((sql, args))
        return await self._conn.fetchval(sql, *args)

    async def execute(self, sql: str, *args: Any) -> Any:
        self._log.append((sql, args))
        return await self._conn.execute(sql, *args)


async def _insert_event(
    conn: Any,
    *,
    chat_id: int = CHAT,
    verdict: str = "allow",
    created_at: int,
    org_id: int | None = None,
    action: str = "none",
) -> int:
    """Записать событие в ``events`` (партиционированную) и вернуть ``id``."""
    return int(
        await conn.fetchval(
            """
            INSERT INTO events (chat_id, org_id, verdict, action, created_at)
            VALUES ($1::bigint, $2::bigint, $3::text, $4::text, $5::bigint)
            RETURNING id
            """,
            chat_id,
            org_id,
            verdict,
            action,
            int(created_at),
        )
    )


async def _insert_chat(
    pool: Any,
    chat_id: int,
    *,
    org_id: int | None = None,
    enabled: bool = True,
    now: int = NOW,
) -> None:
    """Посеять строку ``chats`` (дашборд считает по ней ``chats_total``)."""
    await pool.execute(
        """
        INSERT INTO chats (chat_id, title, enabled, org_id, created_at, updated_at)
        VALUES ($1::bigint, $2::text, $3::boolean, $4::bigint, $5::bigint, $6::bigint)
        """,
        chat_id,
        f"chat {chat_id}",
        enabled,
        org_id,
        now,
        now,
    )


async def _stats_rows(pool: Any) -> list[tuple[int, Any, str, int]]:
    """Все строки ``stats_daily`` в устойчивом порядке: ``(chat, day, verdict, cnt)``."""
    rows = await pool.fetch(
        "SELECT chat_id, day, verdict, cnt FROM stats_daily ORDER BY chat_id, day, verdict"
    )
    return [(int(row["chat_id"]), row["day"], str(row["verdict"]), int(row["cnt"])) for row in rows]


async def _stats_rows_with_org(pool: Any) -> list[tuple[int, int | None, Any, str, int]]:
    """Строки с организацией: ``(chat, org, day, verdict, cnt)``, NULL-org первым."""
    rows = await pool.fetch(
        """
        SELECT chat_id, org_id, day, verdict, cnt
        FROM stats_daily
        ORDER BY chat_id, org_id NULLS FIRST, day, verdict
        """
    )
    return [
        (
            int(row["chat_id"]),
            None if row["org_id"] is None else int(row["org_id"]),
            row["day"],
            str(row["verdict"]),
            int(row["cnt"]),
        )
        for row in rows
    ]


def _non_zero(delta: CounterDelta) -> dict[str, int]:
    """Только ненулевые счётчики дельты (``last_event_at`` сюда не входит)."""
    return {name: int(getattr(delta, name)) for name in COUNTER_FIELDS if getattr(delta, name)}


# ------------------------------------------------------- CounterDelta --------


def test_counter_delta_defaults_are_zero() -> None:
    """Пустая дельта ничего не двигает и сериализуется в нули."""
    delta = CounterDelta()
    assert delta.is_zero() is True
    assert delta.last_event_at is None
    assert delta.as_dict() == {name: 0 for name in COUNTER_FIELDS} | {"last_event_at": None}
    assert zero_counters() == {name: 0 for name in COUNTER_FIELDS}


def test_counter_delta_add_sums_counters_and_takes_max_timestamp() -> None:
    """Слияние дельт: счётчики складываются, ``last_event_at`` — максимум."""
    left = CounterDelta(events_total=2, blocks_total=1, last_event_at=NOW - 10)
    right = CounterDelta(events_total=3, reviews_open=4, last_event_at=NOW)

    merged = left + right

    assert merged.events_total == 5
    assert merged.blocks_total == 1
    assert merged.reviews_open == 4
    assert merged.last_event_at == NOW
    # входные дельты не мутируются
    assert (left.events_total, right.events_total) == (2, 3)


def test_counter_delta_add_keeps_negatives_and_handles_none_timestamp() -> None:
    """Отрицательные дельты складываются как есть (прижимает уже ``apply_delta``)."""
    merged = CounterDelta(reviews_open=3) + CounterDelta(reviews_open=-4)

    assert merged.reviews_open == -1
    assert merged.last_event_at is None
    assert (CounterDelta() + CounterDelta(last_event_at=7)).last_event_at == 7
    assert (CounterDelta(last_event_at=7) + CounterDelta()).last_event_at == 7


def test_counter_delta_add_rejects_foreign_type() -> None:
    """Складывать дельту с не-дельтой нельзя (``NotImplemented`` -> ``TypeError``)."""
    with pytest.raises(TypeError):
        CounterDelta() + 1  # type: ignore[operator]


# ------------------------------------------------------- apply_delta ---------


def test_apply_delta_accumulates_into_snapshot() -> None:
    """Дельты накапливаются на снимке: два одинаковых приращения дают удвоение."""
    first = apply_delta(zero_counters(), CounterDelta(events_total=1, blocks_total=1))
    second = apply_delta(first, CounterDelta(events_total=1, blocks_total=1))

    assert first["events_total"] == 1
    assert second["events_total"] == 2
    assert second["blocks_total"] == 2
    assert set(second) == set(COUNTER_FIELDS) | {"last_event_at"}


def test_apply_delta_clamps_negative_at_zero() -> None:
    """Отрицательный результат прижимается к нулю, а не уходит в минус."""
    snapshot = apply_delta({"reviews_open": 1}, CounterDelta(reviews_open=-1, events_total=1))
    assert snapshot["reviews_open"] == 0

    over = apply_delta({"reviews_open": 1}, CounterDelta(reviews_open=-5))
    assert over["reviews_open"] == 0

    empty = apply_delta(None, CounterDelta(reviews_open=-3))
    assert empty["reviews_open"] == 0


def test_apply_delta_is_pure_and_tolerates_partial_snapshot() -> None:
    """Недостающие ключи снимка считаются нулём, вход не мутируется."""
    current: dict[str, Any] = {"events_total": 3}
    snapshot = apply_delta(current, CounterDelta(blocks_total=2, last_event_at=NOW))

    assert current == {"events_total": 3}
    assert snapshot["events_total"] == 3
    assert snapshot["blocks_total"] == 2
    assert snapshot["members_seen"] == 0
    assert snapshot["staff_count"] == 0
    assert snapshot["last_event_at"] == NOW


def test_apply_delta_does_not_move_last_event_at_backwards() -> None:
    """``last_event_at`` — максимум: старая отметка не затирает новую."""
    snapshot = apply_delta({"last_event_at": NOW}, CounterDelta(last_event_at=NOW - 500))
    assert snapshot["last_event_at"] == NOW
    assert apply_delta({"last_event_at": None}, CounterDelta())["last_event_at"] is None


# ------------------------------------------- delta_for_event / review --------


@pytest.mark.parametrize(
    ("verdict", "action", "expected"),
    [
        # allow: только счётчик событий.
        ("allow", "none", {"events_total": 1}),
        ("allow", None, {"events_total": 1}),
        # block: как COUNT(*) ... verdict = 'block' в web/db_api.list_chats.
        ("block", "none", {"events_total": 1, "blocks_total": 1}),
        ("block", "delete+ban", {"events_total": 1, "blocks_total": 1, "punishments_active": 1}),
        # review без manual:-префикса — открытый карантин.
        ("review", "none", {"events_total": 1, "reviews_open": 1}),
        ("review", "warn", {"events_total": 1, "reviews_open": 1, "warnings_active": 1}),
        # ручное решение по review-событию очередь не открывает.
        ("review", "manual:ban", {"events_total": 1, "punishments_active": 1}),
        ("review", "manual:mute", {"events_total": 1, "punishments_active": 1}),
        ("block", "manual:delete", {"events_total": 1, "blocks_total": 1}),
        # регистр и пробелы не важны.
        (" BLOCK ", " BAN ", {"events_total": 1, "blocks_total": 1, "punishments_active": 1}),
    ],
)
def test_delta_for_event_maps_verdict_and_action(
    verdict: str, action: str | None, expected: dict[str, int]
) -> None:
    """Каждый тип события даёт ровно ожидаемую дельту (сверено с web/db_api.py)."""
    assert _non_zero(delta_for_event(verdict, action)) == expected


@pytest.mark.parametrize("action", ["warn", "delete+warn", "manual:warn", " WARN "])
def test_delta_for_event_counts_warn(action: str) -> None:
    """Действие ``warn`` (в любом составном действии) двигает ``warnings_active``."""
    assert delta_for_event("review", action).warnings_active == 1


@pytest.mark.parametrize("action", ["mute", "ban", " MUTE ", "manual:mute", "delete+ban"])
def test_delta_for_event_counts_active_punishments(action: str) -> None:
    """``mute``/``ban`` двигают ``punishments_active`` (префикс ``manual:`` не мешает)."""
    assert delta_for_event("allow", action).punishments_active == 1


@pytest.mark.parametrize("action", ["kick", "delete", "none", "", None, "manual:unmuteall"])
def test_delta_for_event_ignores_non_punishments(action: str | None) -> None:
    """Остальные действия не считаются активным наказанием и не дают варна."""
    delta = delta_for_event("allow", action)
    assert delta.punishments_active == 0
    assert delta.warnings_active == 0


def test_delta_for_event_never_touches_members_and_staff() -> None:
    """``members_seen``/``staff_count`` двигаются только записью в свои таблицы."""
    delta = delta_for_event("block", "delete+ban+warn")
    assert (delta.members_seen, delta.staff_count) == (0, 0)


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (None, {"reviews_open": -1}),
        ("manual:ban", {"reviews_open": -1, "punishments_active": 1}),
        ("manual:mute", {"reviews_open": -1, "punishments_active": 1}),
        ("manual:warn", {"reviews_open": -1, "warnings_active": 1}),
        ("manual:delete", {"reviews_open": -1}),
    ],
)
def test_delta_for_review_closed(action: str | None, expected: dict[str, int]) -> None:
    """Закрытие карантина: ``reviews_open`` -1 плюс эффект выбранного решения."""
    delta = delta_for_review_closed(action)
    assert _non_zero(delta) == expected
    assert delta.events_total == 0


def test_review_closed_pair_returns_to_zero() -> None:
    """Открытие карантина + его закрытие на снимке дают прежние числа."""
    opened = apply_delta(zero_counters(), delta_for_event("review", "none"))
    closed = apply_delta(opened, delta_for_review_closed("manual:delete"))

    assert opened["reviews_open"] == 1
    assert closed["reviews_open"] == 0
    assert closed["events_total"] == 1


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("delete+ban", {"delete", "ban"}),
        ("manual:ban", {"ban"}),
        ("  MUTE ", {"mute"}),
        ("delete + warn", {"delete", "warn"}),
        ("none", {"none"}),
        ("+", frozenset()),
        ("", frozenset()),
        (None, frozenset()),
    ],
)
def test_action_parts(action: str | None, expected: frozenset[str]) -> None:
    """``events.action`` разбирается в набор видов, ``manual:`` снимается."""
    from app.services.counters import action_parts

    assert action_parts(action) == expected


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("manual:ban", True),
        ("MANUAL:mute", True),
        (" manual:x ", True),
        ("ban", False),
        ("", False),
    ],
)
def test_is_manual_action(action: str, expected: bool) -> None:
    """Ручные решения распознаются по префиксу ``manual:`` (без учёта регистра)."""
    from app.services.counters import is_manual_action

    assert is_manual_action(action) is expected
    assert is_manual_action(None) is False


# ------------------------------------------------------------ время ----------


def test_day_helpers_round_trip_in_utc() -> None:
    """Границы суток — полночь UTC, номер суток — ``created_at // 86400``."""
    day = dt.date(2023, 11, 14)
    start, end = day_bounds(day)
    midnight = dt.datetime(2023, 11, 14, tzinfo=dt.timezone.utc)

    assert start == int(midnight.timestamp())
    assert end - start == 86400
    assert epoch_day(start) == epoch_day(end - 1)
    assert epoch_day(end) == epoch_day(start) + 1
    assert day_of_epoch_day(epoch_day(start)) == day
    assert day_label(day) == "14.11"


@pytest.mark.parametrize(("days", "expected"), [(0, 1), (1, 1), (14, 14), (91, 90), (1000, 90)])
def test_window_days_clamps(days: int, expected: int) -> None:
    """Окно дашборда прижимается к ``1..MAX_DASHBOARD_DAYS``."""
    assert window_days(days) == expected
    assert MAX_DASHBOARD_DAYS == 90


@pytest.mark.parametrize(
    ("bound", "expected"),
    [
        ("FOR VALUES FROM ('1700000000') TO ('1702592000')", (1700000000, 1702592000)),
        ("FOR VALUES FROM (1700000000) TO (1702592000)", (1700000000, 1702592000)),
        ("DEFAULT", None),
        (None, None),
    ],
)
def test_parse_partition_bound(bound: str | None, expected: tuple[int, int] | None) -> None:
    """Границы партиции вытаскиваются из ``relpartbound`` (DEFAULT — ``None``)."""
    from app.db.pg.rollups import _parse_partition_bound

    assert _parse_partition_bound(bound) == expected


# ------------------------------------------------------------ bump -----------


@requires_pg
async def test_bump_creates_row_then_increments(pool: Any) -> None:
    """Новый ключ создаётся, существующий инкрементится — вторая запись суммируется."""
    delta = delta_for_event("block", "delete+ban")

    created = await bump(pool, CHAT, delta, org_id=ORG, now=NOW)
    assert created["chat_id"] == CHAT
    assert created["org_id"] == ORG
    assert created["events_total"] == 1
    assert created["blocks_total"] == 1
    assert created["punishments_active"] == 1
    assert created["reviews_open"] == 0
    assert created["last_event_at"] is None
    assert created["updated_at"] == NOW

    updated = await bump(pool, CHAT, delta, org_id=ORG, now=NOW + 5)
    assert updated["events_total"] == 2
    assert updated["blocks_total"] == 2
    assert updated["punishments_active"] == 2
    assert updated["updated_at"] == NOW + 5


@requires_pg
async def test_bump_is_atomic_under_parallel_writers(pool: Any) -> None:
    """50 параллельных инкрементов дают ровно 50 (нет lost update)."""
    delta = CounterDelta(events_total=1, blocks_total=1)

    results = await asyncio.gather(*(bump(pool, CHAT, delta, now=NOW) for _ in range(50)))

    # каждый ответ — уникальное состояние после своей записи: 1..50 без потерь
    assert sorted(int(item["events_total"]) for item in results) == list(range(1, 51))
    row = await read_counters(pool, CHAT)
    assert row is not None
    assert row["events_total"] == 50
    assert row["blocks_total"] == 50


@requires_pg
async def test_bump_clamps_negative_deltas_at_zero(pool: Any) -> None:
    """Отрицательная дельта на новой строке не создаёт минус (клампится в 0)."""
    fresh = await bump(pool, CHAT, CounterDelta(reviews_open=-3), now=NOW)
    assert fresh["reviews_open"] == 0
    assert fresh["events_total"] == 0

    row = await read_counters(pool, CHAT)
    assert row is not None
    assert row["reviews_open"] == 0


@requires_pg
async def test_bump_decrements_counters(pool: Any) -> None:
    """``delta_for_review_closed`` уменьшает ``reviews_open``, а не застревает.

    Регрессия: ``VALUES`` клампил дельту ``GREATEST(0, $n)`` до нуля, и в
    ``ON CONFLICT`` приходил ``EXCLUDED.x = 0`` — отрицательные дельты
    (закрытие карантина, отзыв варна) молча терялись. Теперь конфликтная
    ветка складывает с сырыми параметрами.
    """
    await bump(pool, CHAT, CounterDelta(reviews_open=3, warnings_active=2), now=NOW)

    closed = await bump(pool, CHAT, delta_for_review_closed("manual:delete"), now=NOW)

    assert closed["reviews_open"] == 2
    assert closed["warnings_active"] == 2


@requires_pg
async def test_bump_last_event_at_only_moves_forward(pool: Any) -> None:
    """``last_event_at`` — максимум из прежнего и нового (старое не затирает новое)."""
    await bump(pool, CHAT, CounterDelta(events_total=1, last_event_at=NOW), now=NOW)
    row = await bump(pool, CHAT, CounterDelta(events_total=1, last_event_at=NOW - 500), now=NOW + 1)

    assert row["last_event_at"] == NOW
    assert row["events_total"] == 2
    assert row["updated_at"] == NOW + 1


@requires_pg
async def test_bump_does_not_erase_org_with_none(pool: Any) -> None:
    """``org_id=None`` не затирает уже проставленную организацию."""
    await bump(pool, CHAT, CounterDelta(events_total=1), org_id=ORG, now=NOW)
    row = await bump(pool, CHAT, CounterDelta(events_total=1), org_id=None, now=NOW)

    assert row["org_id"] == ORG
    assert row["events_total"] == 2


@requires_pg
async def test_bump_inside_caller_transaction_rolls_back(pool: Any) -> None:
    """``bump`` принимает соединение и живёт в чужой транзакции (откат стирает всё)."""
    with pytest.raises(RuntimeError):
        async with pool.acquire() as conn:
            async with conn.transaction():
                await bump(conn, CHAT, CounterDelta(events_total=1, staff_count=4), now=NOW)
                inside = await read_counters(conn, CHAT)
                assert inside is not None
                assert inside["events_total"] == 1
                raise RuntimeError("откат транзакции")

    assert await read_counters(pool, CHAT) is None


# ------------------------------------------------------- read_counters -------


@requires_pg
async def test_read_counters_missing_chat_returns_none(pool: Any) -> None:
    """Чата нет в ``chat_counters`` — ``None``, а не нули."""
    assert await read_counters(pool, CHAT) is None


@requires_pg
async def test_read_counters_returns_python_ints(pool: Any) -> None:
    """Чтение отдаёт обычный словарь с ``int``-ами и всеми полями счётчиков."""
    await bump(pool, CHAT, delta_for_event("block", "delete+ban"), org_id=ORG, now=NOW)

    row = await read_counters(pool, CHAT)
    assert row is not None
    assert row["chat_id"] == CHAT
    assert row["org_id"] == ORG
    assert row["blocks_total"] == 1
    assert row["punishments_active"] == 1
    assert row["last_event_at"] is None
    for name in COUNTER_FIELDS:
        assert isinstance(row[name], int)
    assert set(COUNTER_FIELDS) <= set(row)


@requires_pg
async def test_read_counters_bulk_returns_existing_rows_in_chat_order(pool: Any) -> None:
    """Пачка отдаёт только существующие строки, отсортированные по ``chat_id``."""
    for chat in (CHAT_C, CHAT, CHAT_B):
        await bump(pool, chat, CounterDelta(events_total=1), now=NOW)

    rows = await read_counters_bulk(pool, chat_ids=[CHAT_C, CHAT, CHAT_B, 999])

    assert [row["chat_id"] for row in rows] == [CHAT_C, CHAT_B, CHAT]
    assert all(row["events_total"] == 1 for row in rows)
    assert await read_counters_bulk(pool, chat_ids=[999]) == []
    assert await read_counters_bulk(pool, chat_ids=[]) == []


@requires_pg
async def test_read_counters_bulk_filters_by_org(pool: Any) -> None:
    """Фильтр по организации не подмешивает чужие чаты."""
    await bump(pool, CHAT, CounterDelta(events_total=2), org_id=ORG, now=NOW)
    await bump(pool, CHAT_B, CounterDelta(events_total=3), org_id=ORG_B, now=NOW)

    own = await read_counters_bulk(pool, org_id=ORG)
    everything = await read_counters_bulk(pool)

    assert [(row["chat_id"], row["events_total"]) for row in own] == [(CHAT, 2)]
    assert [row["chat_id"] for row in everything] == [CHAT_B, CHAT]


@requires_pg
async def test_read_counters_bulk_uses_single_query(pool: Any) -> None:
    """N+1 нет: на пачку из 20 чатов уходит ровно один SQL-запрос."""
    chats = [CHAT - index for index in range(20)]
    for chat in chats:
        await bump(pool, chat, CounterDelta(events_total=1), now=NOW)

    recorded: list[tuple[str, tuple[Any, ...]]] = []
    async with pool.acquire() as conn:
        rows = await read_counters_bulk(RecordingConn(conn, recorded), chat_ids=chats)

    assert len(rows) == 20
    assert len(recorded) == 1
    assert "chat_id = ANY(" in recorded[0][0]


# ---------------------------------------------------------- rollup_day -------

DAY1 = dt.date(2023, 11, 14)
DAY0 = DAY1 - dt.timedelta(days=1)
DAY2 = DAY1 + dt.timedelta(days=1)
START1, END1 = day_bounds(DAY1)


@requires_pg
async def test_rollup_day_folds_events_into_stats_daily(pool: Any) -> None:
    """Сутки ``events`` сворачиваются в ``stats_daily`` по ``(chat, verdict)``."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=END1 - 1, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="allow", created_at=START1 + 100, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT_B, verdict="review", created_at=START1 + 200, org_id=ORG)

    written = await rollup_day(pool, day=DAY1)

    assert written == 3
    assert await _stats_rows(pool) == [
        (CHAT_B, DAY1, "review", 1),
        (CHAT, DAY1, "allow", 1),
        (CHAT, DAY1, "block", 2),
    ]
    # сверка с COUNT(*) по тем же критериям
    expected_blocks = await pool.fetchval(
        """
        SELECT COUNT(*) FROM events
        WHERE chat_id = $1::bigint AND verdict = 'block'
          AND created_at >= $2::bigint AND created_at < $3::bigint
        """,
        CHAT,
        START1,
        END1,
    )
    assert int(expected_blocks) == 2


@requires_pg
async def test_rollup_day_is_idempotent(pool: Any) -> None:
    """Повторный прогон за те же сутки не удваивает ``cnt``."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5)
    await _insert_event(pool, chat_id=CHAT, verdict="allow", created_at=START1 + 15)

    first = await rollup_day(pool, day=DAY1)
    second = await rollup_day(pool, day=DAY1)

    assert (first, second) == (2, 2)
    assert await _stats_rows(pool) == [
        (CHAT, DAY1, "allow", 1),
        (CHAT, DAY1, "block", 1),
    ]


@requires_pg
async def test_rollup_day_without_events_writes_nothing(pool: Any) -> None:
    """За день без событий роллап ничего не пишет и возвращает 0."""
    assert await rollup_day(pool, day=DAY1) == 0
    assert await _stats_rows(pool) == []


@requires_pg
async def test_rollup_day_prunes_stale_rows(pool: Any) -> None:
    """Строки дня, у которых в ``events`` не осталось данных, удаляются (prune)."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5)
    assert await rollup_day(pool, day=DAY1) == 1

    await pool.execute(
        "DELETE FROM events WHERE created_at >= $1::bigint AND created_at < $2::bigint",
        START1,
        END1,
    )
    assert await rollup_day(pool, day=DAY1) == 0
    assert await _stats_rows(pool) == []


@requires_pg
async def test_rollup_day_uses_utc_day_boundaries(pool: Any) -> None:
    """Границы суток — ``[полночь UTC, +86400)``: соседние секунды в чужой день."""
    await _insert_event(pool, verdict="block", created_at=START1 - 1)  # вчера, 23:59:59
    await _insert_event(pool, verdict="block", created_at=START1)  # ровно полночь — входит
    await _insert_event(pool, verdict="block", created_at=END1 - 1)  # последняя секунда — входит
    await _insert_event(pool, verdict="block", created_at=END1)  # завтра, 00:00:00

    assert await rollup_day(pool, day=DAY1) == 1
    assert await _stats_rows(pool) == [(CHAT, DAY1, "block", 2)]

    await rollup_day(pool, day=DAY0)
    await rollup_day(pool, day=DAY2)
    assert await _stats_rows(pool) == [
        (CHAT, DAY0, "block", 1),
        (CHAT, DAY1, "block", 2),
        (CHAT, DAY2, "block", 1),
    ]


@requires_pg
async def test_rollup_day_filters_by_org(pool: Any) -> None:
    """``org_id`` ограничивает роллап событиями организации, но не портит чужие дни."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 6, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT_B, verdict="block", created_at=START1 + 7, org_id=ORG_B)

    assert await rollup_day(pool, day=DAY1, org_id=ORG) == 1
    assert await _stats_rows(pool) == [(CHAT, DAY1, "block", 2)]

    assert await rollup_day(pool, day=DAY1) == 2
    assert await _stats_rows(pool) == [
        (CHAT_B, DAY1, "block", 1),
        (CHAT, DAY1, "block", 2),
    ]


@requires_pg
async def test_rollup_day_keeps_orgs_separate_and_is_idempotent(pool: Any) -> None:
    """События одного чата/дня/вердикта в разных организациях — разные строки.

    Старый роллап брал ``MAX(org_id)`` и складывал всё в одну строку; повторный
    прогон должен обновлять те же две строки, а не задваивать их.
    """
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 6, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 7, org_id=ORG_B)

    first = await rollup_day(pool, day=DAY1)
    snapshot = await _stats_rows_with_org(pool)
    second = await rollup_day(pool, day=DAY1)

    assert (first, second) == (2, 2)
    assert (
        await _stats_rows_with_org(pool)
        == snapshot
        == [
            (CHAT, ORG, DAY1, "block", 2),
            (CHAT, ORG_B, DAY1, "block", 1),
        ]
    )


@requires_pg
async def test_rollup_day_keeps_unassigned_org_as_its_own_bucket(pool: Any) -> None:
    """``org_id IS NULL`` — отдельный снимок «не назначено», а не чужая организация."""
    await _insert_event(pool, chat_id=CHAT, verdict="allow", created_at=START1 + 1, org_id=None)
    await _insert_event(pool, chat_id=CHAT, verdict="allow", created_at=START1 + 2, org_id=None)
    await _insert_event(pool, chat_id=CHAT, verdict="allow", created_at=START1 + 3, org_id=ORG)

    assert await rollup_day(pool, day=DAY1) == 2
    assert await rollup_day(pool, day=DAY1) == 2

    assert await _stats_rows_with_org(pool) == [
        (CHAT, None, DAY1, "allow", 2),
        (CHAT, ORG, DAY1, "allow", 1),
    ]


@requires_pg
async def test_rollup_day_prunes_source_day_after_event_moves(pool: Any) -> None:
    """Переезд события в другой день: исходный день чистится, новый считается один раз."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5, org_id=ORG)
    assert await rollup_day(pool, day=DAY1) == 1

    start2, _end2 = day_bounds(DAY2)
    await pool.execute(
        "UPDATE events SET created_at = $1::bigint WHERE created_at = $2::bigint",
        start2 + 5,
        START1 + 5,
    )

    assert await rollup_day(pool, day=DAY1) == 0
    assert await rollup_day(pool, day=DAY2) == 1
    assert await _stats_rows_with_org(pool) == [(CHAT, ORG, DAY2, "block", 1)]


@requires_pg
async def test_rollup_day_follows_org_snapshot_on_move(pool: Any) -> None:
    """Событие переехало в другую организацию: старая строка удаляется, новая — одна."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 6, org_id=ORG_B)
    assert await rollup_day(pool, day=DAY1) == 2

    await pool.execute(
        "UPDATE events SET org_id = $1::bigint WHERE org_id = $2::bigint", ORG_B, ORG
    )

    assert await rollup_day(pool, day=DAY1) == 1
    assert await _stats_rows_with_org(pool) == [(CHAT, ORG_B, DAY1, "block", 2)]


@requires_pg
async def test_rollup_day_scoped_prune_leaves_other_orgs_untouched(pool: Any) -> None:
    """Prune организации не удаляет строку соседней организации с теми же chat/verdict."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 5, org_id=ORG)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=START1 + 6, org_id=ORG_B)
    assert await rollup_day(pool, day=DAY1) == 2

    await pool.execute("DELETE FROM events WHERE org_id = $1::bigint", ORG)

    assert await rollup_day(pool, day=DAY1, org_id=ORG) == 0
    assert await _stats_rows_with_org(pool) == [(CHAT, ORG_B, DAY1, "block", 1)]

    assert await rollup_day(pool, day=DAY1) == 1
    assert await _stats_rows_with_org(pool) == [(CHAT, ORG_B, DAY1, "block", 1)]


# ------------------------------------------------------ backfill_stats -------


@requires_pg
async def test_backfill_stats_covers_range_and_skips_empty_days(pool: Any) -> None:
    """Диапазон включительно, пустые дни просто не дают строк."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=NOW)
    await _insert_event(pool, chat_id=CHAT, verdict="allow", created_at=day_bounds(DAY2)[0] + 10)

    total = await backfill_stats(pool, since=DAY0, until=DAY2)

    assert total == 2
    assert [(row[1], row[3]) for row in await _stats_rows(pool)] == [(DAY1, 1), (DAY2, 1)]
    assert {row[1] for row in await _stats_rows(pool)} == {DAY1, DAY2}


@requires_pg
async def test_backfill_stats_is_idempotent(pool: Any) -> None:
    """Повторный бэкфилл безопасен: числа те же."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=NOW)

    first = await backfill_stats(pool, since=DAY0, until=DAY1)
    snapshot = await _stats_rows(pool)
    second = await backfill_stats(pool, since=DAY0, until=DAY1)

    assert first == second == 1
    assert await _stats_rows(pool) == snapshot


@requires_pg
async def test_backfill_stats_rejects_reversed_range(pool: Any) -> None:
    """``until < since`` — ошибка, а не тихий ноль."""
    with pytest.raises(ValueError):
        await backfill_stats(pool, since=DAY2, until=DAY0)


# ---------------------------------------------------------- retention -------


@requires_pg
async def test_retention_deletes_only_rows_older_than_cutoff(pool: Any) -> None:
    """Удаляется строго ``created_at < cutoff``; свежее и ровно порог остаются."""
    cutoff = NOW - 2 * 86400
    await _insert_event(pool, verdict="block", created_at=cutoff - 1)
    await _insert_event(pool, verdict="allow", created_at=cutoff)
    await _insert_event(pool, verdict="allow", created_at=NOW)

    result = await retention(pool, keep_days=2, now=NOW)

    assert result["cutoff"] == cutoff
    assert result["deleted"] == 1
    assert result["dropped_partitions"] == []
    remaining = await pool.fetch("SELECT created_at FROM events ORDER BY created_at")
    assert [int(row["created_at"]) for row in remaining] == [cutoff, NOW]


@requires_pg
async def test_retention_keep_days_zero_deletes_everything(pool: Any) -> None:
    """``keep_days=0`` — истории не остаётся."""
    for offset in (10, 20, 30):
        await _insert_event(pool, verdict="allow", created_at=NOW - offset)

    result = await retention(pool, keep_days=0, now=NOW)

    assert result["deleted"] == 3
    assert await pool.fetchval("SELECT COUNT(*) FROM events") == 0


@requires_pg
async def test_retention_prunes_old_stats_days_only(pool: Any) -> None:
    """``stats_keep_days`` чистит старые дни ``stats_daily``, не трогая свежие."""
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=NOW)
    await _insert_event(pool, chat_id=CHAT, verdict="block", created_at=day_bounds(DAY0)[0] + 60)
    await rollup_day(pool, day=DAY1)
    await rollup_day(pool, day=DAY0)
    assert {row[1] for row in await _stats_rows(pool)} == {DAY0, DAY1}

    result = await retention(pool, keep_days=30, now=NOW, stats_keep_days=0)

    assert result["stats_deleted"] == 1
    assert result["deleted"] == 0  # события не тронуты
    assert [row[1] for row in await _stats_rows(pool)] == [DAY1]


@requires_pg
async def test_retention_drops_fully_old_partition(pool: Any) -> None:
    """Партиция целиком ниже порога отцепляется и удаляется (``detach_drop``)."""
    name = "events_p2_test_old"
    old_start, old_end = day_bounds(dt.date(2023, 1, 1))[0], day_bounds(dt.date(2023, 2, 1))[0]
    # DDL на диске O: бывает медленным (каталог пересоздаёт relfilenode) — даём запас.
    await pool.execute(
        f"CREATE TABLE {name} PARTITION OF events FOR VALUES FROM ({old_start}) TO ({old_end})",
        timeout=180,
    )
    try:
        await _insert_event(pool, verdict="block", created_at=old_start + 60)
        await _insert_event(pool, verdict="allow", created_at=NOW)

        result = await retention(pool, keep_days=30, now=NOW, detach_drop=True)

        assert name in result["dropped_partitions"]
        assert await pool.fetchval("SELECT to_regclass($1)::text", name) is None
        assert await pool.fetchval("SELECT COUNT(*) FROM events") == 1
    finally:
        await pool.execute(f"DROP TABLE IF EXISTS {name}", timeout=180)


# --------------------------------------------------------- dashboard --------


async def _seed_dashboard_data(pool: Any) -> None:
    """Небольшой предсказуемый набор: два чата, две организации, два дня."""
    await _insert_chat(pool, CHAT, org_id=ORG)
    await _insert_chat(pool, CHAT_B, org_id=ORG_B, enabled=False)

    # События + счётчики «как в продакшне»: запись и bump одной транзакцией.
    async with pool.acquire() as conn:
        async with conn.transaction():
            for verdict, action in (("block", "delete+ban"), ("block", "none"), ("allow", "none")):
                await _insert_event(
                    conn, chat_id=CHAT, verdict=verdict, created_at=NOW, org_id=ORG, action=action
                )
                await bump(conn, CHAT, delta_for_event(verdict, action), org_id=ORG, now=NOW)
            await _insert_event(
                conn, chat_id=CHAT_B, verdict="review", created_at=NOW - 86400, org_id=ORG_B
            )
            await bump(
                conn, CHAT_B, delta_for_event("review", "none"), org_id=ORG_B, now=NOW - 86400
            )
    await backfill_stats(pool, since=DAY0, until=DAY1)


@requires_pg
async def test_read_dashboard_kpis_match_counters_and_sql_counts(pool: Any) -> None:
    """KPI берутся из счётчиков и совпадают с ``COUNT(*)`` по тем же критериям."""
    await _seed_dashboard_data(pool)

    dash = await read_dashboard(pool, now=NOW, days=1)
    kpis = dash["kpis"]

    assert await pool.fetchval("SELECT COUNT(*) FROM events") == kpis["events_total"] == 4
    assert kpis["blocks_total"] == 2
    assert kpis["reviews_open"] == 1
    assert kpis["punishments_active"] == 1
    assert kpis["warnings_active"] == 0
    assert kpis["chats_total"] == 2
    assert kpis["chats_enabled"] == 1
    # ровно те же критерии, что в web/db_api.list_chats
    assert kpis["blocks_total"] == await pool.fetchval(
        "SELECT COUNT(*) FROM events WHERE verdict = 'block'"
    )
    assert kpis["reviews_open"] == await pool.fetchval(
        "SELECT COUNT(*) FROM events WHERE verdict = 'review' AND action NOT LIKE 'manual:%'"
    )
    assert dash["sources"] == {"daily": "stats_daily", "counters": "chat_counters"}


@requires_pg
async def test_read_dashboard_verdicts_and_daily_buckets(pool: Any) -> None:
    """Вердикты и график считаются по ``stats_daily`` внутри окна ``days``."""
    await _seed_dashboard_data(pool)

    dash = await read_dashboard(pool, now=NOW, days=1)

    assert dash["days"] == 1
    assert dash["generated_at"] == NOW
    assert dash["verdicts"] == {"allow": 1, "review": 1, "block": 2}
    assert dash["kpis"]["events_in_window"] == 4
    # окно — те же сутки, что и в web/db_api: [now - days*86400 .. now]
    assert [bucket["day"] for bucket in dash["daily"]] == [epoch_day(NOW - 86400), epoch_day(NOW)]
    assert [bucket["date"] for bucket in dash["daily"]] == ["13.11", "14.11"]
    assert dash["daily"][1] == {
        "day": epoch_day(NOW),
        "date": "14.11",
        "total": 3,
        "blocks": 2,
        "reviews": 0,
    }
    assert dash["daily"][0]["total"] == 1
    assert dash["daily"][0]["reviews"] == 1
    assert len(dash["chats"]) == 2


@requires_pg
async def test_read_dashboard_filters_by_org(pool: Any) -> None:
    """Фильтр организации сужает и график, и счётчики."""
    await _seed_dashboard_data(pool)

    dash = await read_dashboard(pool, now=NOW, days=1, org_id=ORG)

    assert dash["org_id"] == ORG
    assert dash["kpis"]["events_total"] == 3
    assert dash["kpis"]["chats_total"] == 1
    assert dash["verdicts"] == {"allow": 1, "review": 0, "block": 2}
    assert [row["chat_id"] for row in dash["chats"]] == [CHAT]


@requires_pg
async def test_read_dashboard_on_empty_database(pool: Any) -> None:
    """Пустая установка не падает и отдаёт нули на всю глубину окна."""
    dash = await read_dashboard(pool, now=NOW, days=3)

    assert dash["verdicts"] == {"allow": 0, "review": 0, "block": 0}
    assert dash["kpis"]["events_total"] == 0
    assert dash["kpis"]["chats_total"] == 0
    assert dash["chats"] == []
    assert len(dash["daily"]) == 4  # days + текущие сутки, как в web/db_api
    assert all(bucket["total"] == 0 for bucket in dash["daily"])


@requires_pg
async def test_read_dashboard_clamps_days_window(pool: Any) -> None:
    """Глубина окна прижимается к ``1..MAX_DASHBOARD_DAYS``."""
    assert (await read_dashboard(pool, now=NOW, days=1000))["days"] == MAX_DASHBOARD_DAYS
    assert len((await read_dashboard(pool, now=NOW, days=1000))["daily"]) == 91
    assert len((await read_dashboard(pool, now=NOW, days=0))["daily"]) == 2


@requires_pg
async def test_read_dashboard_reads_only_aggregates(pool: Any) -> None:
    """Горячий путь не трогает ``events``: 3 запроса, в планах нет скана истории."""
    await _seed_dashboard_data(pool)

    recorded: list[tuple[str, tuple[Any, ...]]] = []
    async with pool.acquire() as conn:
        dash = await read_dashboard(RecordingConn(conn, recorded), now=NOW, days=14)

    assert dash["kpis"]["events_total"] == 4
    # 1) один запрос по stats_daily, 2) один по chat_counters, 3) один по chats
    assert len(recorded) == 3
    sql_text = " ".join(sql for sql, _ in recorded).lower()
    assert "from events" not in sql_text
    assert "from events_default" not in sql_text
    assert "from stats_daily" in sql_text
    assert "from chat_counters" in sql_text
    # COUNT(*) допустим только по крошечной таблице chats, не по истории
    count_statements = [sql for sql, _ in recorded if "count(" in sql.lower()]
    assert len(count_statements) == 1
    assert "from chats" in count_statements[0].lower()

    # и структурно: EXPLAIN каждого запроса не содержит таблицу events
    # (``Connection.explain`` в asyncpg 0.32 нет, поэтому параметры заменяем на
    # типизированные NULL — форма плана от этого не меняется)
    for sql, _args in recorded:
        plan_sql = re.sub(r"\$\d+::(\w+(?:\[\])?)", r"NULL::\1", sql)
        plan = str(await pool.fetch(f"EXPLAIN (FORMAT JSON) {plan_sql}"))
        assert "events" not in plan.lower(), f"скан истории в плане: {plan}"
