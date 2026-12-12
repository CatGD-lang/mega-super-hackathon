"""Тесты общего узкого фасета ``incident_texts``.

SQLite проверяется полностью и изолированно (временная БД + миграции).
PostgreSQL-кейсы с живым сервером помечены ``PG_ONLY`` и без ``SHIELD_PG_DSN``
скипаются. Форма SQL для PG (single UPSERT в ``save``, TTL-фильтр в ``get``,
явный ``purge``) проверяется на фейковом соединении — без живого Postgres.

Проверяем ровно то, что обещал фасет: условия хранения те же (review/block,
сработавшие правила, не ``no_punish``), обрезка до ``TEXT_LIMIT``, upsert по
``event_id``, ретеншен из ``settings`` с явным переопределением, что ``save``/
``get`` не делают глобального DELETE (PG), ``purge`` — отдельная явная чистка,
и «хук не роняет модерацию».
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
import pytest_asyncio

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    Verdict,
    VerdictAction,
)
from app.db.database import connect, init_db
from app.db.incident_text_store import (
    DAY,
    DEFAULT_RETENTION_DAYS,
    MAX_RETENTION_DAYS,
    RETENTION_SETTING,
    TEXT_LIMIT,
    IncidentTextFacet,
    SqliteIncidentTextStore,
    clip_text,
    retention_seconds,
    should_store_text,
    store_incident_text,
)
from app.db.pg.incident_texts import PgIncidentTextStore
from app.db.repositories import EventRepository, SettingsRepository
from app.services import queue as queue_service
from tests.pg_support import PG_DSN, PgRaw
from tests.pg_support import available as pg_available

CHAT_ID = -1001
OTHER_CHAT = -1002
USER = 5
NOW = 2_000_000_000

PG_ONLY = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)
SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "pg" / "schema.sql"


# ------------------------------------------------------------- SQLite -----


@pytest_asyncio.fixture
async def conn(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """Свежая SQLite-БД со всеми миграциями на каждый тест."""
    db = await connect(tmp_path / "incident_texts.db")
    await init_db(db)
    try:
        yield db
    finally:
        await db.close()


def finding(rule_id: str = "spam.ads", score: int = 40) -> Finding:
    return Finding(
        rule_id=rule_id,
        title="Реклама",
        category=Category.SPAM,
        severity=Severity.MEDIUM,
        score=score,
        action_hint=ActionHint.CONTRIBUTE,
        detector="test",
    )


def verdict(action: VerdictAction, *findings: Finding, no_punish: bool = False) -> Verdict:
    score = max((item.score for item in findings), default=0)
    return Verdict(score=score, action=action, findings=tuple(findings), no_punish=no_punish)


async def add_event(
    conn: aiosqlite.Connection,
    *,
    chat_id: int = CHAT_ID,
    created_at: int = NOW,
) -> int:
    """Событие нужно только SQLite: там ``incident_texts`` держит FK на ``events``."""
    return await EventRepository(conn).add(
        chat_id,
        verdict="review",
        user_id=USER,
        message_id=10,
        score=40,
        findings=[],
        now=created_at,
    )


async def count_texts(conn: aiosqlite.Connection) -> int:
    async with conn.execute("SELECT COUNT(*) FROM incident_texts") as cur:
        row = await cur.fetchone()
    return int(row[0])


@pytest.fixture
def sqlite_store(conn: aiosqlite.Connection) -> SqliteIncidentTextStore:
    return SqliteIncidentTextStore(conn, clock=lambda: NOW)


# ------------------------------------------------------------- протокол ----


def test_facets_match_protocol(conn: aiosqlite.Connection) -> None:
    """Обе реализации структурно — ``IncidentTextFacet`` (без живой БД)."""
    assert isinstance(SqliteIncidentTextStore(conn), IncidentTextFacet)
    assert isinstance(PgIncidentTextStore(pool=object()), IncidentTextFacet)


def test_predicate_matches_sqlite_reference() -> None:
    """Условия хранения не расширены: совпадают с сервисным эталоном."""
    cases = [
        verdict(VerdictAction.REVIEW, finding()),
        verdict(VerdictAction.BLOCK, finding(score=90)),
        # Чистое сообщение на проверке (политика первого сообщения) — не храним.
        verdict(VerdictAction.REVIEW),
        verdict(VerdictAction.ALLOW, finding(score=5)),
        verdict(VerdictAction.REVIEW, finding(), no_punish=True),
    ]
    for sample in cases:
        assert should_store_text(sample) is queue_service.should_store_text(sample)


def test_clip_text_and_retention_helpers() -> None:
    assert clip_text("   ") == ""
    assert clip_text("  спам  ") == "спам"
    assert len(clip_text("я" * (TEXT_LIMIT + 500))) == TEXT_LIMIT
    assert retention_seconds(None) == DEFAULT_RETENTION_DAYS * DAY
    assert retention_seconds(0) == DAY  # минимум — 1 день
    assert retention_seconds(999) == MAX_RETENTION_DAYS * DAY
    assert retention_seconds("7") == 7 * DAY


# -------------------------------------------------------------- SQLite ----


async def test_sqlite_empty_not_stored_and_truncated(
    conn: aiosqlite.Connection, sqlite_store: SqliteIncidentTextStore
) -> None:
    event_id = await add_event(conn)
    assert not await sqlite_store.save(event_id, CHAT_ID, "   ", now=NOW)
    assert await sqlite_store.get(event_id, now=NOW) is None
    assert await sqlite_store.save(event_id, CHAT_ID, "я" * (TEXT_LIMIT + 500), now=NOW)
    stored = await sqlite_store.get(event_id, now=NOW)
    assert stored is not None and len(stored) == TEXT_LIMIT


async def test_sqlite_upsert_by_event_id(
    conn: aiosqlite.Connection, sqlite_store: SqliteIncidentTextStore
) -> None:
    event_id = await add_event(conn)
    assert await sqlite_store.save(event_id, CHAT_ID, "первый", now=NOW)
    assert await sqlite_store.save(event_id, OTHER_CHAT, "второй", now=NOW + 60)
    assert await sqlite_store.get(event_id, now=NOW + 60) == "второй"
    assert await count_texts(conn) == 1
    async with conn.execute("SELECT chat_id, created_at FROM incident_texts") as cur:
        row = await cur.fetchone()
    # Upsert по event_id меняет текст и created_at, но не chat_id: событие
    # принадлежит своему чату, второй save не перепривязывает строку.
    assert row["chat_id"] == CHAT_ID
    assert row["created_at"] == NOW + 60


async def test_sqlite_purges_expired_on_access(
    conn: aiosqlite.Connection, sqlite_store: SqliteIncidentTextStore
) -> None:
    old_id = await add_event(conn)
    fresh_id = await add_event(conn)
    await sqlite_store.save(old_id, CHAT_ID, "старый", now=NOW - 31 * DAY)
    await sqlite_store.save(fresh_id, CHAT_ID, "свежий", now=NOW - 29 * DAY)
    assert await sqlite_store.get(old_id, now=NOW) is None
    assert await sqlite_store.get(fresh_id, now=NOW) == "свежий"
    # Срок хранения настраивается ключом settings и сужает окно.
    await SettingsRepository(conn).set(RETENTION_SETTING, "7")
    assert await sqlite_store.get(fresh_id, now=NOW) is None


async def test_sqlite_explicit_retention_overrides_setting(conn: aiosqlite.Connection) -> None:
    event_id = await add_event(conn)
    await SettingsRepository(conn).set(RETENTION_SETTING, "30")
    store = SqliteIncidentTextStore(conn, retention_days=1, clock=lambda: NOW)
    await store.save(event_id, CHAT_ID, "текст", now=NOW - 2 * DAY)
    assert await store.purge(now=NOW) == 1
    assert await store.get(event_id, now=NOW) is None


# ---------------------------------------------------------------- хук ------


class _BrokenStore:
    """Стор, который всегда падает: хук обязан вернуть False, не исключение."""

    async def save(self, event_id: int, chat_id: int, text: str, *, now: int | None = None) -> bool:
        raise RuntimeError("нет соединения")

    async def get(self, event_id: int, *, now: int | None = None) -> str | None:
        raise RuntimeError("нет соединения")

    async def purge(self, *, now: int | None = None) -> int:
        raise RuntimeError("нет соединения")

    async def retention(self) -> int:
        raise RuntimeError("нет соединения")


async def test_hook_respects_policy_and_never_fails(
    conn: aiosqlite.Connection, sqlite_store: SqliteIncidentTextStore
) -> None:
    flagged = verdict(VerdictAction.REVIEW, finding())
    clean = verdict(VerdictAction.REVIEW)
    harmful = verdict(VerdictAction.REVIEW, finding(), no_punish=True)

    assert not await store_incident_text(None, 1, CHAT_ID, "x", flagged, now=NOW)
    assert not await store_incident_text(sqlite_store, 1, CHAT_ID, "x", clean, now=NOW)
    assert not await store_incident_text(sqlite_store, 1, CHAT_ID, "x", harmful, now=NOW)
    assert not await store_incident_text(_BrokenStore(), 1, CHAT_ID, "x", flagged, now=NOW)

    event_id = await add_event(conn)
    assert await store_incident_text(sqlite_store, event_id, CHAT_ID, "спам", flagged, now=NOW)
    assert await sqlite_store.get(event_id, now=NOW) == "спам"


# -------------------------------------------- PostgreSQL без живого сервера --


class _ScriptedConn:
    """Фейковое соединение: пишет вызовы ``fetchval`` и отдаёт заданные значения."""

    def __init__(self, *results: Any) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self._results = list(results)

    async def fetchval(self, sql: str, *params: Any) -> Any:
        self.calls.append((sql, params))
        return self._results.pop(0) if self._results else None


def _pg_store(conn: _ScriptedConn) -> PgIncidentTextStore:
    # retention_days явный: не дёргаем настройку, видим только SQL самой операции.
    return PgIncidentTextStore(conn, retention_days=30, clock=lambda: NOW)


async def test_pg_save_is_single_upsert_without_delete() -> None:
    """``save`` — ровно один UPSERT, никакого глобального DELETE."""
    conn = _ScriptedConn(1)
    store = _pg_store(conn)
    assert await store.save(5, CHAT_ID, "текст", now=NOW)
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "INSERT INTO incident_texts" in sql
    assert "ON CONFLICT (event_id) DO UPDATE" in sql
    assert "DELETE" not in sql
    assert params == (5, CHAT_ID, "текст", NOW)


async def test_pg_error_does_not_display_driver_detail() -> None:
    import traceback

    class FailingConnection:
        async def fetchval(self, *_args: Any) -> None:
            raise ValueError("sensitive message body")

    store = PgIncidentTextStore(FailingConnection(), retention_days=30)
    with pytest.raises(RuntimeError, match="ValueError") as error:
        await store.save(1, 2, "message", now=100)
    assert "sensitive message body" not in "".join(traceback.format_exception(error.value))


async def test_pg_get_filters_ttl_without_delete() -> None:
    """``get`` отсекает по ``created_at >= now - retention``, без DELETE."""
    conn = _ScriptedConn(None)
    store = _pg_store(conn)
    assert await store.get(5, now=NOW) is None
    assert len(conn.calls) == 1
    sql, params = conn.calls[0]
    assert "created_at >=" in sql and "DELETE" not in sql
    assert params == (5, NOW - 30 * DAY)


async def test_pg_ttl_hides_then_explicit_purge_deletes() -> None:
    """``get`` прячет просроченное без DELETE, затем явный ``purge`` чистит."""
    conn = _ScriptedConn(None, 2)
    store = _pg_store(conn)
    assert await store.get(5, now=NOW) is None
    assert await store.purge(now=NOW) == 2
    get_sql, _ = conn.calls[0]
    purge_sql, purge_params = conn.calls[1]
    assert "created_at >=" in get_sql and "DELETE" not in get_sql
    assert "DELETE FROM incident_texts" in purge_sql
    assert purge_params == (NOW - 30 * DAY,)


async def test_pg_empty_text_leaves_no_sql() -> None:
    conn = _ScriptedConn()
    store = _pg_store(conn)
    assert not await store.save(5, CHAT_ID, "   ", now=NOW)
    assert conn.calls == []


# ------------------------------------------------------------ PostgreSQL ---


async def _apply_schema() -> None:
    """Идемпотентно накатить ``db/pg/schema.sql`` (один раз за сессию)."""
    import asyncpg

    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn = await asyncpg.connect(PG_DSN, timeout=30)
    try:
        await asyncio.wait_for(conn.execute(sql), timeout=180)
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def pg_schema() -> Iterator[None]:
    if not pg_available():
        yield
        return
    asyncio.run(_apply_schema())
    yield


@pytest_asyncio.fixture
async def pg_store(pg_schema: None) -> AsyncIterator[PgIncidentTextStore]:
    """Свежий пул и пустые таблицы на каждый PG-тест."""
    import asyncpg

    pool = await asyncpg.create_pool(PG_DSN, min_size=1, max_size=2, timeout=30, command_timeout=60)
    async with PgRaw() as raw:
        await raw.reset()
    try:
        yield PgIncidentTextStore(pool, clock=lambda: NOW)
    finally:
        await pool.close()
        async with PgRaw() as raw:
            await raw.reset()


async def pg_count() -> int:
    async with PgRaw() as raw:
        rows = await raw.fetch("SELECT count(*) AS total FROM incident_texts")
    return int(rows[0]["total"])


async def pg_set_setting(value: str) -> None:
    async with PgRaw() as raw:
        await raw.run(
            """
            INSERT INTO settings(key, value, updated_at) VALUES ($1, $2, $3)
            ON CONFLICT (key) DO UPDATE SET
                value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
            """,
            RETENTION_SETTING,
            value,
            NOW,
        )


@PG_ONLY
async def test_pg_upserts_without_event_row(pg_store: PgIncidentTextStore) -> None:
    """FK нет: текст пишется, даже если события в партициях уже нет."""
    assert await pg_store.save(777, CHAT_ID, "первый", now=NOW)
    assert await pg_store.save(777, OTHER_CHAT, "второй", now=NOW + 60)
    assert await pg_store.get(777, now=NOW + 60) == "второй"
    assert await pg_count() == 1


@PG_ONLY
async def test_pg_get_filters_ttl_then_explicit_purge(pg_store: PgIncidentTextStore) -> None:
    """``get`` отсекает просроченное по TTL без DELETE; чистит только ``purge``."""
    await pg_store.save(801, CHAT_ID, "старый", now=NOW - 31 * DAY)
    await pg_store.save(802, CHAT_ID, "свежий", now=NOW - 29 * DAY)
    # Просроченный не отдаётся фильтром, но физически ещё лежит.
    assert await pg_store.get(801, now=NOW) is None
    assert await pg_store.get(802, now=NOW) == "свежий"
    assert await pg_count() == 2
    # Явная чистка удаляет просроченный, свежий остаётся.
    assert await pg_store.purge(now=NOW) == 1
    assert await pg_count() == 1


@PG_ONLY
async def test_pg_uses_settings_retention(pg_store: PgIncidentTextStore) -> None:
    await pg_set_setting("7")
    await pg_store.save(811, CHAT_ID, "давний", now=NOW - 29 * DAY)
    assert await pg_store.get(811, now=NOW) is None


@PG_ONLY
async def test_pg_explicit_retention_overrides_setting(pg_store: PgIncidentTextStore) -> None:
    await pg_set_setting("30")
    store = PgIncidentTextStore(pg_store.pool, retention_days=1, clock=lambda: NOW)
    assert await store.save(821, CHAT_ID, "текст", now=NOW - 2 * DAY)
    assert await store.purge(now=NOW) == 1
    assert await store.get(821, now=NOW) is None
