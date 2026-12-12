"""Тесты узкого ``ReportStore``: SQLite-эталон и PostgreSQL-реализация.

SQLite-кейсы (``ReportRepository``) идут всегда. PG-кейсы (``PgReportStore``)
скипаются без ``SHIELD_PG_DSN`` — обычный прогон живой PostgreSQL не требует.

Главный PG-кейс — гонка двух ``claim`` одного автора с разными ``message_id``:
под READ COMMITTED без сериализации оба прошли бы кулдаун. Тест фиксирует, что
advisory-замок на ``(chat_id, reporter_id)`` пропускает ровно одну жалобу.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio

from app.db.pg.reports import PgReportStore
from app.db.repositories import Repositories
from app.services import reports
from app.services.reports import ReportStore
from tests.pg_support import PG_DSN, PgRaw
from tests.pg_support import available as pg_available

CHAT = -1001234567890
REPORTER = 10
AUTHOR = 5
NOW = 1000

pg_skip = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "pg" / "schema.sql"


# --------------------------------------------------------- SQLite-эталон -----


async def test_sqlite_repository_satisfies_protocol(db: aiosqlite.Connection) -> None:
    assert isinstance(reports.ReportRepository(db), ReportStore)


async def test_sqlite_claim_ok_then_duplicate(db: aiosqlite.Connection) -> None:
    store = reports.ReportRepository(db)

    first = await store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW)
    duplicate = await store.claim(CHAT, 40, REPORTER + 1, AUTHOR, now=NOW)

    assert first.status == reports.OK and first.report_id is not None
    assert duplicate.status == reports.DUPLICATE
    assert await store.count(CHAT) == 1


async def test_sqlite_cooldown_same_reporter_other_message(db: aiosqlite.Connection) -> None:
    store = reports.ReportRepository(db)
    await store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW)

    blocked = await store.claim(CHAT, 41, REPORTER, AUTHOR, now=NOW + 5)
    same_message = await store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW + 5)

    assert blocked.status == reports.COOLDOWN
    assert blocked.retry_after == reports.REPORT_COOLDOWN - 5
    # Дубль важнее кулдауна — как в эталоне.
    assert same_message.status == reports.DUPLICATE
    assert (
        await store.claim(CHAT, 41, REPORTER, AUTHOR, now=NOW + reports.REPORT_COOLDOWN + 1)
    ).status == reports.OK


async def test_sqlite_same_message_in_other_chat_is_not_duplicate(
    db: aiosqlite.Connection,
) -> None:
    store = reports.ReportRepository(db)

    first = await store.claim(-1, 40, 1, AUTHOR, now=NOW)
    second = await store.claim(-2, 40, 2, AUTHOR, now=NOW)

    assert (first.status, second.status) == (reports.OK, reports.OK)


async def test_sqlite_attach_release_count(db: aiosqlite.Connection) -> None:
    store = reports.ReportRepository(db)
    claim = await store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW)
    assert claim.report_id is not None

    await store.attach_event(claim.report_id, 7)
    async with db.execute("SELECT event_id FROM reports WHERE id = ?", (claim.report_id,)) as cur:
        row = await cur.fetchone()
    assert row is not None and row["event_id"] == 7
    assert await store.count(CHAT) == 1

    await store.release(claim.report_id)
    assert await store.count(CHAT) == 0


async def test_submit_report_accepts_injected_store(db: aiosqlite.Connection) -> None:
    """Путь PG-монтажа: стор передаётся явно, ``conn`` не нужен."""
    repos = Repositories.from_connection(db)

    result = await reports.submit_report(
        repos,
        None,
        chat_id=CHAT,
        chat_title=None,
        message_id=40,
        reporter_id=REPORTER,
        target_id=AUTHOR,
        now=NOW,
        store=reports.ReportRepository(db),
    )

    assert result.status == reports.OK and result.event_id is not None
    assert await reports.ReportRepository(db).count(CHAT) == 1


async def test_submit_report_without_conn_or_store_raises(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    with pytest.raises(TypeError):
        await reports.submit_report(
            repos,
            None,
            chat_id=CHAT,
            chat_title=None,
            message_id=40,
            reporter_id=REPORTER,
            target_id=AUTHOR,
            now=NOW,
        )


# ------------------------------------------------------ PostgreSQL-бэкенд ----


async def _apply_schema() -> None:
    """Накатить ``db/pg/schema.sql`` (идемпотентно, множественные стейтменты)."""
    import asyncpg

    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn = await asyncpg.connect(PG_DSN, timeout=30)
    try:
        await asyncio.wait_for(conn.execute(sql), timeout=180)
    finally:
        await conn.close()


async def _reset() -> None:
    """Вычистить таблицы приложения (хелпер из ``tests/pg_support.py``)."""
    async with PgRaw() as raw:
        await raw.reset()


@pytest.fixture(scope="session")
def pg_schema() -> Iterator[None]:
    """Схема накатывается один раз за сессию, в отдельном (не тестовом) цикле."""
    asyncio.run(_apply_schema())
    yield


@pytest_asyncio.fixture
async def pg_store(pg_schema: None) -> AsyncIterator[PgReportStore]:
    import asyncpg

    pool = await asyncpg.create_pool(PG_DSN, min_size=1, max_size=4, timeout=30, command_timeout=60)
    await _reset()
    try:
        yield PgReportStore(pool)
    finally:
        await _reset()
        await pool.close()


@pg_skip
async def test_pg_store_satisfies_protocol(pg_store: PgReportStore) -> None:
    assert isinstance(pg_store, ReportStore)


@pg_skip
async def test_pg_claim_ok_then_duplicate(pg_store: PgReportStore) -> None:
    first = await pg_store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW)
    duplicate = await pg_store.claim(CHAT, 40, REPORTER + 1, AUTHOR, now=NOW)

    assert first.status == reports.OK and first.report_id is not None
    assert duplicate.status == reports.DUPLICATE
    assert await pg_store.count(CHAT) == 1


@pg_skip
async def test_pg_cooldown_same_reporter_other_message(pg_store: PgReportStore) -> None:
    await pg_store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW)

    blocked = await pg_store.claim(CHAT, 41, REPORTER, AUTHOR, now=NOW + 5)
    same_message = await pg_store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW + 5)

    assert blocked.status == reports.COOLDOWN
    assert blocked.retry_after == reports.REPORT_COOLDOWN - 5
    assert same_message.status == reports.DUPLICATE
    assert (
        await pg_store.claim(CHAT, 41, REPORTER, AUTHOR, now=NOW + reports.REPORT_COOLDOWN + 1)
    ).status == reports.OK


@pg_skip
async def test_pg_same_message_in_other_chat_is_not_duplicate(
    pg_store: PgReportStore,
) -> None:
    first = await pg_store.claim(-1, 40, 1, AUTHOR, now=NOW)
    second = await pg_store.claim(-2, 40, 2, AUTHOR, now=NOW)

    assert (first.status, second.status) == (reports.OK, reports.OK)


@pg_skip
async def test_pg_attach_release_count(pg_store: PgReportStore) -> None:
    claim = await pg_store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW)
    assert claim.report_id is not None

    await pg_store.attach_event(claim.report_id, 7)
    async with PgRaw() as raw:
        rows = await raw.fetch("SELECT event_id FROM reports WHERE id = $1", claim.report_id)
    assert rows[0]["event_id"] == 7
    assert await pg_store.count(CHAT) == 1

    await pg_store.release(claim.report_id)
    assert await pg_store.count(CHAT) == 0


@pg_skip
async def test_pg_concurrent_same_reporter_different_message_is_serialized(
    pg_store: PgReportStore,
) -> None:
    """Гонка разных message_id одного автора: ровно один ok, второй — cooldown."""
    results = await asyncio.gather(
        pg_store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW),
        pg_store.claim(CHAT, 41, REPORTER, AUTHOR, now=NOW),
    )

    assert sorted(result.status for result in results) == sorted([reports.OK, reports.COOLDOWN])
    assert await pg_store.count(CHAT) == 1


@pg_skip
async def test_pg_concurrent_same_message_two_reporters_collapses(
    pg_store: PgReportStore,
) -> None:
    """Гонка одного message_id разными авторами: ровно один ok, второй — duplicate."""
    results = await asyncio.gather(
        pg_store.claim(CHAT, 40, REPORTER, AUTHOR, now=NOW),
        pg_store.claim(CHAT, 40, REPORTER + 1, AUTHOR, now=NOW),
    )

    assert sorted(result.status for result in results) == sorted([reports.OK, reports.DUPLICATE])
    assert await pg_store.count(CHAT) == 1
