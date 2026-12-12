"""Тесты обслуживания месячных партиций ``events`` и ретеншена на живой БД.

DSN берётся из ``SHIELD_PG_DSN`` (``tests/pg_support.py``), без него файл
скипается. Тесты чистят только свои строки/партиции через ``DELETE`` и
``DROP TABLE`` — ``TRUNCATE`` на стенде медленный и не нужен.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.db.pg.migrate import apply_schema, month_bounds
from app.db.pg.partitions import (
    PARTITION_LOCK_KEY,
    drop_old_partitions,
    ensure_months,
    purge_expired,
    run_maintenance,
)
from app.db.pg.pool import open_pool
from tests.pg_support import PG_DSN, PgRaw, available

pytestmark = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI = PROJECT_ROOT / "scripts" / "maintain_partitions.py"

#: Фиксированная «сегодня» — тесты не зависят от календаря.
FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc).timestamp()
FIXED_DT = datetime.fromtimestamp(FIXED_NOW, tz=timezone.utc)


async def _monthly_partitions(conn: Any) -> list[str]:
    """Фактические месячные партиции ``events`` (без ``events_default``)."""
    rows = await conn.fetch(
        """
        SELECT c.relname AS name
        FROM pg_class c
        JOIN pg_inherits i ON i.inhrelid = c.oid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = 'events' AND c.relname <> 'events_default'
        ORDER BY c.relname
        """
    )
    return [row["name"] for row in rows]


async def _ensure_schema(conn: Any) -> None:
    """Накатить схему, если ``events`` ещё нет (идемпотентно)."""
    if await conn.fetchval("SELECT to_regclass('events')") is None:
        await apply_schema(conn)


async def _clean(conn: Any) -> None:
    """Убрать месячные партиции и строки, созданные тестами (без TRUNCATE)."""
    if await conn.fetchval("SELECT to_regclass('events')") is None:
        return
    for name in await _monthly_partitions(conn):
        await conn.execute(f"DROP TABLE IF EXISTS {name}")
    await conn.execute("DELETE FROM events")
    await conn.execute("DELETE FROM update_dedup")
    await conn.execute("DELETE FROM action_outbox")
    await conn.execute("DELETE FROM portal_sessions")


async def _insert_event(conn: Any, created_at: int) -> str:
    """Вставить событие и вернуть партицию, в которую оно легло."""
    await conn.execute(
        "INSERT INTO events (chat_id, verdict, created_at) VALUES ($1, 'allow', $2)",
        1,
        created_at,
    )
    return await conn.fetchval(
        "SELECT tableoid::regclass::text FROM events WHERE created_at = $1", created_at
    )


@pytest_asyncio.fixture
async def pool() -> AsyncIterator[Any]:
    """Пул на тестовую БД; партиции и строки чистятся до и после теста."""
    made = await open_pool(PG_DSN, min_size=1, max_size=3, command_timeout=600)
    try:
        async with made.acquire() as conn:
            await _ensure_schema(conn)
            await _clean(conn)
        yield made
    finally:
        try:
            async with made.acquire() as conn:
                await _clean(conn)
        finally:
            await made.close()


# --------------------------------------------------------------- partitions -----


async def test_ensure_months_creates_back_and_ahead(pool: Any) -> None:
    """Создаются месяц назад и месяц вперёд, повторный вызов возвращает пусто."""
    created = await ensure_months(pool, now=FIXED_NOW, months_back=1, months_ahead=1)
    assert created == [
        "events_2026_11",
        "events_2026_12",
        "events_2027_01",
    ]
    async with pool.acquire() as conn:
        assert await _monthly_partitions(conn) == created

    again = await ensure_months(pool, now=FIXED_NOW, months_back=1, months_ahead=1)
    assert again == []


async def test_row_routing_on_month_boundaries(pool: Any) -> None:
    """Первый и последний тик месяца попадают ровно в партицию своего месяца."""
    await ensure_months(pool, now=FIXED_NOW, months_back=1, months_ahead=1)
    async with pool.acquire() as conn:
        for year, month in ((2026, 12), (2027, 1), (2026, 11)):
            start, end = month_bounds(year, month)
            expected = f"events_{year:04d}_{month:02d}"
            assert await _insert_event(conn, start) == expected
            assert await _insert_event(conn, end - 1) == expected
        # предыдущий тик прошлого месяца уходит в свою партицию
        assert await _insert_event(conn, month_bounds(2026, 10)[1] - 1) == "events_default"


async def test_drop_old_partitions_dry_run_then_drop(pool: Any) -> None:
    """Старая партиция находится по dry_run и удаляется; свежие не трогаются."""
    await ensure_months(pool, now=FIXED_NOW, months_back=0, months_ahead=0)
    start_2019, end_2019 = month_bounds(2019, 1)
    async with pool.acquire() as conn:
        await conn.execute(
            f"CREATE TABLE events_2019_01 PARTITION OF events "
            f"FOR VALUES FROM ({start_2019}) TO ({end_2019})"
        )
    try:
        dry = await drop_old_partitions(pool, now=FIXED_NOW, keep_months=12, dry_run=True)
        assert dry == ["events_2019_01"]
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT to_regclass('events_2019_01')") is not None

        dropped = await drop_old_partitions(pool, now=FIXED_NOW, keep_months=12)
        assert dropped == ["events_2019_01"]
        async with pool.acquire() as conn:
            assert await conn.fetchval("SELECT to_regclass('events_2019_01')") is None
            # события_default и актуальные месяцы остались на месте
            assert await conn.fetchval("SELECT to_regclass('events_default')") is not None
            assert await _monthly_partitions(conn) == ["events_2026_12"]
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DROP TABLE IF EXISTS events_2019_01")


async def test_default_partition_is_never_dropped(pool: Any) -> None:
    """``events_default`` не попадает в список кандидатов даже при keep_months=0."""
    async with pool.acquire() as conn:
        await _insert_event(conn, 1_000_000_000)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM events")
    async with pool.acquire() as conn:
        assert await conn.fetchval("SELECT to_regclass('events_default')") is not None
    assert await drop_old_partitions(pool, now=FIXED_NOW, keep_months=0, dry_run=True) == []
    assert await drop_old_partitions(pool, now=FIXED_NOW, keep_months=0) == []


# --------------------------------------------------------------------- purge -----


async def test_purge_expired_keeps_active_rows(pool: Any) -> None:
    """Истёкшие строки удаляются, активные/будущие остаются."""
    now = int(FIXED_NOW)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO update_dedup (bot_id, update_id, created_at) VALUES "
            "(1, 1, $1), (1, 2, $2)",
            now - 200_000,
            now - 10,
        )
        for key, status, updated, next_at in (
            ("k-done", "done", now - 700_000, now - 700_000),
            ("k-failed", "failed", now - 700_000, now - 700_000),
            ("k-dead", "dead", now - 700_000, now - 700_000),
            ("k-pending", "pending", now - 700_000, now + 5_000),
            ("k-running", "running", now - 700_000, now - 700_000),
            ("k-fresh", "done", now - 10, now - 10),
        ):
            await conn.execute(
                "INSERT INTO action_outbox "
                "(chat_id, kind, idempotency_key, status, attempts, "
                " next_attempt_at, created_at, updated_at) "
                "VALUES (1, 'delete', $1, $2, 1, $3, $4, $5)",
                key,
                status,
                next_at,
                now - 800_000,
                updated,
            )
        await conn.execute(
            "INSERT INTO portal_sessions (token, telegram_id, created_at, expires_at) "
            "VALUES ('expired', 1, $1, $2), ('just-expired', 1, $1, $3), ('alive', 1, $1, $4)",
            now - 1000,
            now - 100,
            now - 50,
            now + 3600,
        )

    purged = await purge_expired(pool, now=FIXED_NOW)
    assert purged == {"update_dedup": 1, "action_outbox": 3, "portal_sessions": 2}

    async with pool.acquire() as conn:
        dedup = await conn.fetch("SELECT update_id FROM update_dedup ORDER BY update_id")
        assert [row["update_id"] for row in dedup] == [2]
        outbox = await conn.fetch("SELECT idempotency_key FROM action_outbox ORDER BY id")
        assert [row["idempotency_key"] for row in outbox] == [
            "k-pending",
            "k-running",
            "k-fresh",
        ]
        sessions = await conn.fetch("SELECT token FROM portal_sessions")
        assert [row["token"] for row in sessions] == ["alive"]


# ----------------------------------------------------------------- maintenance -----


async def test_run_maintenance_skips_when_lock_busy(pool: Any) -> None:
    """Второй обслуживающий процесс не работает, пока лок занят; лок отпущен."""
    async with PgRaw() as db:
        await db.run("SELECT pg_try_advisory_lock($1)", PARTITION_LOCK_KEY)
        try:
            busy = await run_maintenance(
                pool, now=FIXED_NOW, months_back=0, months_ahead=0, dry_run=True
            )
            assert busy["skipped"] is True
            assert busy["reason"] == "advisory_lock_busy"
            assert busy["created"] == [] and busy["dropped"] == []
        finally:
            await db.run("SELECT pg_advisory_unlock($1)", PARTITION_LOCK_KEY)

    report = await run_maintenance(pool, now=FIXED_NOW, months_back=0, months_ahead=0, dry_run=True)
    assert report["skipped"] is False
    assert report["created"] == ["events_2026_12"]


# ------------------------------------------------------------------------- cli -----


def _run_cli(
    args: list[str], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Запустить CLI отдельным процессом (как cron) и вернуть результат."""
    return subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )


async def test_cli_dry_run_exits_zero_with_json(pool: Any) -> None:
    """``--dry-run`` печатает JSON-отчёт и завершается с кодом 0."""
    proc = _run_cli(["--dsn", PG_DSN, "--dry-run", "--months-back", "0", "--months-ahead", "0"])
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["skipped"] is False
    assert isinstance(report["created"], list)
    assert isinstance(report["dropped"], list)
    assert report["purged"] == {}


def test_cli_without_dsn_exits_one() -> None:
    """Без ``--dsn`` и без ``SHIELD_PG_DSN`` — код 1 и понятная ошибка."""
    env = os.environ.copy()
    env.pop("SHIELD_PG_DSN", None)
    proc = _run_cli([], env=env)
    assert proc.returncode == 1
    error = json.loads(proc.stderr.strip().splitlines()[-1])
    assert "DSN" in error["error"]
