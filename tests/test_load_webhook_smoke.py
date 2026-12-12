"""Smoke-тест нагрузочного бенча webhook: маленький прогон без сети и БД.

200 апдейтов, concurrency 4, 10% дублей, дедуп в памяти. Проверяется не
производительность (она зависит от машины), а контракт: все уникальные
``update_id`` дошли до шардов ровно по разу, дубли отсечены, метрики посчитаны.
"""

from __future__ import annotations

from typing import Any

from bench.load_webhook import LoadConfig, run_bench

EXPECTED_KEYS = {
    "kind",
    "config",
    "unique_updates",
    "elapsed_s",
    "drain_s",
    "throughput",
    "latency_ms",
    "status_counts",
    "accepted",
    "duplicate_hits",
    "dispatched",
    "dispatch",
    "backpressure",
    "invariants",
    "ok",
}


async def test_smoke_memory_dedup_idempotent() -> None:
    """200 отправок с 10% дублей: dispatched == unique, дубли не доходят до шардов."""
    cfg = LoadConfig(updates=200, concurrency=4, dup_ratio=0.1, dedup="memory", seed=7)
    report: dict[str, Any] = await run_bench(cfg)

    assert EXPECTED_KEYS <= report.keys()
    assert report["kind"] == "webhook"
    assert report["unique_updates"] == 180
    assert report["throughput"]["attempts"] == 200

    # Идемпотентность: каждый уникальный update_id — ровно один вызов обработчика.
    assert report["dispatched"] == report["unique_updates"]
    assert report["dispatch"]["unique_ids"] == report["unique_updates"]
    assert report["dispatch"]["duplicates_dispatched"] == 0
    assert report["dispatch"]["max_per_id"] == 1
    assert report["dispatch"]["missing"] == 0

    # Дубли дошли до HTTP-слоя и были отсечены дедупом.
    assert report["duplicate_hits"] > 0
    assert report["status_counts"]["200_accepted"] == 180
    assert report["status_counts"]["200_duplicate"] == 20

    # Метрики посчитаны и выглядят правдоподобно.
    assert report["elapsed_s"] > 0
    assert report["throughput"]["updates_per_s"] > 0
    assert report["latency_ms"]["n"] == 200
    assert 0.0 < report["latency_ms"]["p50"] <= report["latency_ms"]["p99"]
    assert report["backpressure"]["rejected"] == 0
    assert all(report["invariants"].values())
    assert report["ok"] is True


async def test_smoke_no_duplicates() -> None:
    """Без дублей: duplicate_hits == 0, все апдейты приняты и обработаны."""
    cfg = LoadConfig(updates=40, concurrency=2, dup_ratio=0.0, dedup="memory", seed=1)
    report = await run_bench(cfg)

    assert report["unique_updates"] == 40
    assert report["duplicate_hits"] == 0
    assert report["dispatched"] == 40
    assert report["ok"] is True
