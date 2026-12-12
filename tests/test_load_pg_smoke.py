"""Смоук-тесты нагрузочного харнесса чтений PG (``bench/load_pg.py``).

Как это устроено:

* чистые тесты CLI/весов/нормализации идут всегда — им не нужен сервер;
* тесты реального прогона помечены ``skipif`` и без ``SHIELD_PG_DSN`` скипаются
  (обычный прогон в main не требует живого Postgres);
* прогон игрушечный: ``concurrency=2``, ``duration`` ~1.5 c, маленький объём
  синтетики — файл укладывается в несколько секунд;
* проверяется не «красивое число rps», а корректность структуры отчёта:
  rps > 0, перцентили упорядочены (p50 <= p95 <= p99 <= max), ошибок нет.

Запуск::

    $env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_r5"
    python -m pytest tests/test_load_pg_smoke.py -q
"""

from __future__ import annotations

import json

import pytest

from bench.load_pg import (
    DEFAULT_MIX,
    MIN_DURATION,
    OPS,
    LoadConfig,
    _build_parser,
    main,
    parse_mix,
    run_from_args,
    run_load,
)
from tests.pg_support import PG_DSN
from tests.pg_support import available as pg_available

pg_only = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

#: Минимальный, но честный профиль: два воркера и пара секунд.
SMOKE_ARGS = [
    "--rows",
    "400",
    "--concurrency",
    "2",
    "--duration",
    "1.5",
    "--warmup",
    "0.2",
    "--pool-min",
    "1",
    "--pool-max",
    "4",
]


# ------------------------------------------------------------------ CLI ----


def test_parse_mix_normalizes_weights() -> None:
    """``60/30/10`` -> доли, сумма ровно 1, порядок как в ``OPS``."""
    mix = parse_mix(DEFAULT_MIX)
    assert list(mix) == list(OPS)
    assert mix["list_chats"] == pytest.approx(0.6)
    assert mix["list_events"] == pytest.approx(0.3)
    assert mix["dashboard_stats"] == pytest.approx(0.1)
    assert sum(mix.values()) == pytest.approx(1.0)
    # Другие разделители и неравные веса тоже допустимы.
    assert parse_mix("3,1:1")["list_chats"] == pytest.approx(0.6)


@pytest.mark.parametrize("raw", ["60/30", "60/30/10/0", "a/b/c", "-1/2/1", "0/0/0"])
def test_parse_mix_rejects_garbage(raw: str) -> None:
    """Мусор в ``--mix`` — ``ValueError``, а не падение посреди прогона."""
    with pytest.raises(ValueError):
        parse_mix(raw)


def test_cli_defaults_and_overrides() -> None:
    """Дефолты CLI соответствуют брифу, а ключи переопределяются."""
    parser = _build_parser()
    defaults = parser.parse_args([])
    assert defaults.concurrency == 8
    assert defaults.duration == 10.0
    assert defaults.mix == DEFAULT_MIX
    assert defaults.rows == 0
    assert defaults.rollups == "build"

    args = parser.parse_args(
        ["--dsn", "postgresql://x/y", "--rows", "500", "--concurrency", "3", "--report", "md"]
    )
    assert args.rows == 500
    assert args.concurrency == 3
    assert args.report == "md"


def test_config_normalized_clamps_values() -> None:
    """Нулевой параллелизм и пул «наоборот» не ломают прогон."""
    cfg = LoadConfig(
        dsn="postgresql://x/y",
        concurrency=0,
        duration=0.0,
        pool_min=5,
        pool_max=2,
        warmup=-1.0,
    ).normalized()
    assert cfg.concurrency == 1
    assert cfg.duration == MIN_DURATION
    assert cfg.pool_max == cfg.pool_min == 5
    assert cfg.warmup == 0.0


# ----------------------------------------------------------- реальный PG ----


@pg_only
async def test_load_pg_report_structure() -> None:
    """Прогон на живом PG: структура отчёта, перцентили, ноль ошибок."""
    args = _build_parser().parse_args(["--dsn", PG_DSN, *SMOKE_ARGS])
    payload = await run_load(run_from_args(args))

    assert payload["skipped"] is False
    assert payload["kind"] == "pg"
    total = payload["total"]
    assert total["ops"] > 0
    assert total["rps"] > 0
    assert total["errors"] == 0
    assert total["p50"] <= total["p95"] <= total["p99"] <= total["max"]

    assert set(payload["per_op"]) == set(OPS)
    for name, item in payload["per_op"].items():
        assert item["ops"] > 0, name
        assert item["rps"] > 0, name
        assert item["errors"] == 0, name
        assert 0.0 <= item["p50"] <= item["p95"] <= item["p99"] <= item["max"], name
        assert item["weight"] > 0.0, name

    pool = payload["pool"]
    assert pool["min_size"] <= pool["size"] <= pool["max_size"]
    assert pool["hold_mean_ms"] > 0.0
    assert pool["acquire_wait_mean_ms"] >= 0.0

    data = payload["data"]
    assert data["events_total"] > 0
    assert data["chats_total"] > 0
    assert data["rollup_rows"]["chat_counters"] > 0
    assert data["rollup_rows"]["stats_daily"] > 0
    assert payload["ok"] is True


@pg_only
async def test_load_pg_markdown_report(capsys: pytest.CaptureFixture[str]) -> None:
    """``--report md`` печатает таблицу, а CLI возвращает 0."""
    code = await main(["--dsn", PG_DSN, *SMOKE_ARGS, "--duration", "1", "--report", "md"])
    out = capsys.readouterr().out
    assert code == 0
    assert "| op |" in out
    assert "list_chats" in out
    assert "dashboard_stats" in out


@pg_only
async def test_load_pg_json_report(capsys: pytest.CaptureFixture[str]) -> None:
    """``--report json`` — валидный JSON с теми же ключами, что у ``run_load``."""
    code = await main(["--dsn", PG_DSN, *SMOKE_ARGS, "--duration", "1", "--report", "json"])
    out = capsys.readouterr().out
    assert code == 0
    start = out.index("{")
    payload = json.loads(out[start:])
    assert payload["total"]["rps"] > 0
    assert payload["per_op"]["list_events"]["errors"] == 0
    assert payload["dsn"].startswith("postgresql://")


async def test_skip_without_dsn(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Без DSN — SKIP и код 0: нагрузка опциональна, CI её не ждёт."""
    monkeypatch.delenv("SHIELD_PG_DSN", raising=False)
    code = await main(["--report", "json"])
    out = capsys.readouterr().out
    assert code == 0
    assert "SKIP" in out
