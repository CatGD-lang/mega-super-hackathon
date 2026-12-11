"""Smoke-тесты бенчмарка: генератор, timeit, CLI и SLA-гейт.

Всё работает на временном SQLite в ``tmp_path`` и маленьких объёмах, поэтому
прогон быстрый и не требует сети (кроме локального файла БД).
"""

from __future__ import annotations

import json

import aiosqlite
import pytest_asyncio

from app.db.database import connect, init_db
from bench import run as bench_run
from bench.synthetic import SyntheticConfig, data_profile, populate_sqlite


@pytest_asyncio.fixture
async def bench_db(tmp_path) -> aiosqlite.Connection:
    """Изолированная временная БД со схемой бота."""
    conn = await connect(tmp_path / "bench.db")
    await init_db(conn)
    try:
        yield conn
    finally:
        await conn.close()


async def _count(conn: aiosqlite.Connection, table: str) -> int:
    async with conn.execute(f"SELECT COUNT(*) AS n FROM {table}") as cur:
        row = await cur.fetchone()
    return int(row["n"])


async def test_generate_counts_and_verdict_distribution(bench_db) -> None:
    """50 чатов × 20 событий: счётчики строк и распределение вердиктов."""
    cfg = SyntheticConfig(chats=50, events_per_chat=20, users_per_chat=8, seed=7, days=10)
    result = await populate_sqlite(bench_db, cfg, batch=64)

    assert result.inserted["chats"] == 50
    assert result.inserted["events"] == 1000
    assert result.inserted["seen_users"] == 400
    assert await _count(bench_db, "chats") == 50
    assert await _count(bench_db, "events") == 1000
    assert await _count(bench_db, "seen_users") == 400

    total = 1000
    allow = result.verdicts.get("allow", 0)
    review = result.verdicts.get("review", 0)
    block = result.verdicts.get("block", 0)  # block + delete (delete -> block)
    assert allow + review + block == total
    assert abs(allow / total - 0.70) < 0.06
    assert abs(review / total - 0.20) < 0.06
    assert abs(block / total - 0.10) < 0.05

    # У заблокированного события должен быть непустой findings_json.
    async with bench_db.execute(
        "SELECT findings_json FROM events WHERE verdict = 'block' LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    findings = json.loads(row["findings_json"])
    assert findings and findings[0]["rule_id"] and findings[0]["category"]


async def test_generator_is_deterministic(tmp_path) -> None:
    """Одинаковый seed -> одинаковые счётчики строк и вердиктов."""
    cfg = SyntheticConfig(chats=20, events_per_chat=15, users_per_chat=6, seed=123, days=5)
    results = []
    for name in ("a.db", "b.db"):
        conn = await connect(tmp_path / name)
        await init_db(conn)
        try:
            results.append(await populate_sqlite(conn, cfg, batch=32))
        finally:
            await conn.close()
    first, second = results
    assert first.inserted == second.inserted
    assert first.verdicts == second.verdicts


async def test_data_profile_counts() -> None:
    """Оценка объёма совпадает с произведением параметров."""
    cfg = SyntheticConfig(chats=100, events_per_chat=10, users_per_chat=5)
    profile = data_profile(cfg)
    assert profile["events_total"] == 1000
    assert profile["users_total"] == 500
    assert profile["approx_rows"]["events"] == 1000
    assert profile["approx_total_rows"] >= 1000 + 500 + 100


async def test_timeit_returns_monotonic_percentiles() -> None:
    """p50 <= p95 <= p99 <= max, n равно числу замеров."""

    async def work() -> int:
        return sum(range(200))

    stats = await bench_run.timeit(work, iters=25, warmup=3)
    assert stats.n == 25
    assert 0.0 <= stats.p50 <= stats.p95 <= stats.p99 <= stats.max
    assert stats.mean >= 0.0


def test_cli_parses_arguments() -> None:
    """Разбор флагов CLI не падает и раскладывает значения по полям."""
    args = bench_run._build_parser().parse_args(
        [
            "--profile",
            "small",
            "--backend",
            "pg",
            "--dsn",
            "postgresql://u:p@localhost/db",
            "--report",
            "json",
            "--rows",
            "5",
            "--iters",
            "7",
            "--assert-sla",
        ]
    )
    assert args.profile == "small"
    assert args.backend == "pg"
    assert args.dsn == "postgresql://u:p@localhost/db"
    assert args.report == "json"
    assert args.rows == 5
    assert args.iters == 7
    assert args.assert_sla is True


async def test_assert_sla_passes_with_generous_limits(tmp_path, monkeypatch) -> None:
    """На заведомо щедрых порогах CLI возвращает 0."""
    monkeypatch.setattr(
        bench_run,
        "SLA_MS",
        {"dashboard_stats": 10_000.0, "list_events": 10_000.0, "list_chats": 10_000.0},
    )
    code = await bench_run.main(
        [
            "--profile",
            "smoke",
            "--backend",
            "sqlite",
            "--rows",
            "20",
            "--iters",
            "3",
            "--warmup",
            "1",
            "--db",
            str(tmp_path / "generous.db"),
            "--assert-sla",
        ]
    )
    assert code == 0


async def test_assert_sla_fails_with_tiny_limits(tmp_path, monkeypatch) -> None:
    """При нереально низких порогах SLA-гейт возвращает 1."""
    monkeypatch.setattr(
        bench_run,
        "SLA_MS",
        {"dashboard_stats": 0.000001, "list_events": 0.000001, "list_chats": 0.000001},
    )
    code = await bench_run.main(
        [
            "--profile",
            "smoke",
            "--backend",
            "sqlite",
            "--rows",
            "10",
            "--iters",
            "2",
            "--warmup",
            "1",
            "--db",
            str(tmp_path / "strict.db"),
            "--assert-sla",
        ]
    )
    assert code == 1
