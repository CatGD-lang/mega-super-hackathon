"""Бенч-харнесс чтений дашборда Phylax Chat Manager.

Меряем p50/p95/p99 горячих запросов (``list_chats`` / ``list_events`` /
``dashboard_stats``) на готовой базе. Сейчас реально исполняется SQLite
(``web.db_api``); PostgreSQL — заготовка на том же сценарии: если есть DSN и
драйвер ``asyncpg``, читаем напрямую по схеме ``db/pg/schema.sql``, иначе
профиль помечается «skip».

CLI::

    python -m bench.run --profile smoke --backend sqlite --report md --assert-sla

Код возврата 1 — только при ``--assert-sla`` и превышении SLA.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from bench.synthetic import SyntheticConfig, data_profile, populate_pg, populate_sqlite

# SLA по p95 (миллисекунды) из постановки задачи.
SLA_MS: Final[dict[str, float]] = {
    "dashboard_stats": 300.0,
    "list_events": 120.0,
    "list_chats": 200.0,
}

# Профили: события/пользователи масштабируются вместе с числом чатов.
_PROFILES: Final[dict[str, dict[str, int]]] = {
    "smoke": {"chats": 1_000, "events_per_chat": 100, "users_per_chat": 25, "days": 30},
    "small": {"chats": 10_000, "events_per_chat": 100, "users_per_chat": 50, "days": 90},
    "full": {"chats": 100_000, "events_per_chat": 100, "users_per_chat": 50, "days": 90},
}

_DEFAULT_ITERS: Final[dict[str, int]] = {"smoke": 30, "small": 20, "full": 10}


@dataclass(slots=True)
class Stats:
    """Итоги замеров одной функции. Все значения — миллисекунды."""

    p50: float
    p95: float
    p99: float
    mean: float
    max: float
    n: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "p50": round(self.p50, 3),
            "p95": round(self.p95, 3),
            "p99": round(self.p99, 3),
            "mean": round(self.mean, 3),
            "max": round(self.max, 3),
            "n": self.n,
        }


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Перцентиль линейной интерполяцией; на отсортированном ряду монотонен."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    rank = (n - 1) * (pct / 100.0)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return sorted_values[low]
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


async def timeit(fn: Any, *, iters: int = 50, warmup: int = 5) -> Stats:
    """Замерить асинхронную ``fn`` через ``time.perf_counter``.

    ``warmup`` прогонов разогревают кэши драйвера/ОС и не попадают в выборку.
    """
    iters = max(1, int(iters))
    for _ in range(max(0, int(warmup))):
        await fn()

    samples: list[float] = []
    for _ in range(iters):
        started = time.perf_counter()
        await fn()
        samples.append((time.perf_counter() - started) * 1000.0)

    samples.sort()
    return Stats(
        p50=_percentile(samples, 50),
        p95=_percentile(samples, 95),
        p99=_percentile(samples, 99),
        mean=sum(samples) / len(samples),
        max=samples[-1],
        n=len(samples),
    )


def _sla_and_status(metrics: dict[str, Stats]) -> dict[str, dict[str, Any]]:
    """Сравнить p95 каждого замера с SLA."""
    report: dict[str, dict[str, Any]] = {}
    for name, stats in metrics.items():
        limit = SLA_MS.get(name)
        if limit is None:
            report[name] = {"limit_ms": None, "ok": None}
            continue
        report[name] = {
            "limit_ms": limit,
            "p95_ms": round(stats.p95, 3),
            "ok": stats.p95 <= limit,
        }
    return report


async def bench_reads(
    conn: Any,
    *,
    kind: str = "sqlite",
    profile: str = "small",
    iters: int | None = None,
    warmup: int = 3,
    now: int | None = None,
) -> dict[str, Any]:
    """Замерить чтения дашборда. ``kind`` — ``"sqlite"`` или ``"pg"``."""
    run_iters = iters if iters is not None else _DEFAULT_ITERS.get(profile, 20)
    if kind == "pg":
        return await _bench_reads_pg(conn, profile=profile, iters=run_iters, warmup=warmup)

    from web import db_api

    now_ts = int(now) if now is not None else int(time.time())
    readers: dict[str, Any] = {
        "list_chats": lambda: db_api.list_chats(conn, now=now_ts),
        "list_events": lambda: db_api.list_events(conn, limit=100),
        "dashboard_stats": lambda: db_api.dashboard_stats(conn, days=14, now=now_ts),
    }
    metrics: dict[str, Stats] = {}
    for name, reader in readers.items():
        metrics[name] = await timeit(reader, iters=run_iters, warmup=warmup)

    return {
        "kind": "sqlite",
        "profile": profile,
        "metrics": {name: stats.as_dict() for name, stats in metrics.items()},
        "sla": _sla_and_status(metrics),
        "skipped": False,
    }


async def _bench_reads_pg(conn: Any, *, profile: str, iters: int, warmup: int) -> dict[str, Any]:
    """Заготовка замеров на PostgreSQL (asyncpg). Требует готовую схему."""
    if conn is None:
        return {
            "kind": "pg",
            "profile": profile,
            "skipped": True,
            "reason": "нет соединения PostgreSQL: укажите --dsn и драйвер asyncpg",
            "metrics": {},
            "sla": {},
        }
    try:

        async def read_chats() -> Any:
            return await conn.fetch("SELECT * FROM chats ORDER BY chat_id LIMIT 500")

        async def read_events() -> Any:
            return await conn.fetch(
                "SELECT * FROM events ORDER BY created_at DESC, id DESC LIMIT 100"
            )

        async def read_dashboard() -> Any:
            return await conn.fetch(
                "SELECT verdict, COUNT(*) AS n FROM events WHERE created_at >= $1 GROUP BY verdict",
                int(time.time()) - 14 * 86400,
            )
    except Exception:  # noqa: BLE001 - заготовка: любые сбои -> skip
        return {
            "kind": "pg",
            "profile": profile,
            "skipped": True,
            "reason": "не удалось подготовить PG-запросы (схема/драйвер)",
            "metrics": {},
            "sla": {},
        }

    metrics: dict[str, Stats] = {}
    try:
        for name, reader in (
            ("list_chats", read_chats),
            ("list_events", read_events),
            ("dashboard_stats", read_dashboard),
        ):
            metrics[name] = await timeit(reader, iters=iters, warmup=warmup)
    except Exception as exc:  # noqa: BLE001 - заготовка: сбой запроса -> skip
        return {
            "kind": "pg",
            "profile": profile,
            "skipped": True,
            "reason": f"PG-замер не удался: {exc!r}",
            "metrics": {},
            "sla": {},
        }

    return {
        "kind": "pg",
        "profile": profile,
        "metrics": {name: stats.as_dict() for name, stats in metrics.items()},
        "sla": _sla_and_status(metrics),
        "skipped": False,
    }


def _print_table(payload: dict[str, Any]) -> None:
    """Напечатать человекочитаемую таблицу замеров."""
    print(f"backend={payload['kind']} profile={payload['profile']}")
    if payload.get("skipped"):
        print(f"  SKIP: {payload.get('reason')}")
        return
    header = f"{'metric':<18}{'p50':>9}{'p95':>9}{'p99':>9}{'mean':>9}{'max':>9}{'n':>6}{'SLA':>8}"
    print(header)
    for name, stats in payload["metrics"].items():
        sla = payload["sla"].get(name, {})
        limit = sla.get("limit_ms")
        mark = "ok" if sla.get("ok") else ("FAIL" if sla.get("ok") is False else "-")
        limit_str = f"{limit:.0f}" if limit is not None else "-"
        print(
            f"{name:<18}{stats['p50']:>9.2f}{stats['p95']:>9.2f}{stats['p99']:>9.2f}"
            f"{stats['mean']:>9.2f}{stats['max']:>9.2f}{stats['n']:>6}{limit_str:>6} {mark}"
        )


def _render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        f"### Бенчмарк: `{payload['kind']}` / `{payload['profile']}`",
        "",
    ]
    if payload.get("skipped"):
        lines.append(f"_SKIP: {payload.get('reason')}_")
        return "\n".join(lines)
    lines.append("| metric | p50, ms | p95, ms | p99, ms | mean, ms | max, ms | n | SLA p95 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for name, stats in payload["metrics"].items():
        sla = payload["sla"].get(name, {})
        limit = sla.get("limit_ms")
        mark = "ok" if sla.get("ok") else ("FAIL" if sla.get("ok") is False else "-")
        limit_str = f"{limit:.0f} ms ({mark})" if limit is not None else "-"
        lines.append(
            f"| {name} | {stats['p50']:.2f} | {stats['p95']:.2f} | {stats['p99']:.2f} "
            f"| {stats['mean']:.2f} | {stats['max']:.2f} | {stats['n']} | {limit_str} |"
        )
    return "\n".join(lines)


def _config_for_args(args: argparse.Namespace) -> SyntheticConfig:
    """Собрать ``SyntheticConfig`` из выбранного профиля и переопределений CLI."""
    params = dict(_PROFILES[args.profile])
    if args.rows is not None:
        params["chats"] = int(args.rows)
    params["incident_texts"] = bool(args.incident_texts)
    params["incident_texts_days"] = max(0, int(args.incident_texts_days))
    return SyntheticConfig(**params)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bench.run",
        description="Бенчмарк чтений дашборда Phylax Chat Manager на синтетических данных.",
    )
    parser.add_argument("--profile", choices=sorted(_PROFILES), default="smoke")
    parser.add_argument("--backend", choices=("sqlite", "pg"), default="sqlite")
    parser.add_argument("--dsn", default=None, help="DSN PostgreSQL (для --backend pg)")
    parser.add_argument("--report", choices=("json", "md"), default=None)
    parser.add_argument(
        "--rows",
        type=int,
        default=None,
        help="Переопределить число чатов для быстрой точечной проверки",
    )
    parser.add_argument("--iters", type=int, default=None, help="Число замеров на функцию")
    parser.add_argument("--warmup", type=int, default=3, help="Прогревочные прогоны")
    parser.add_argument("--batch", type=int, default=1000, help="Размер батча вставки")
    parser.add_argument(
        "--incident-texts",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Заполнять incident_texts текстами флаговых событий (PG-режим)",
    )
    parser.add_argument(
        "--incident-texts-days",
        type=int,
        default=30,
        help="Глубина хранения текстов, дней (0 — весь диапазон профиля)",
    )
    parser.add_argument(
        "--assert-sla",
        action="store_true",
        help="Вернуть код 1, если p95 любого замера превышает SLA",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Путь к SQLite-файлу (по умолчанию временный, создаётся заново)",
    )
    parser.add_argument(
        "--populate-pg",
        action="store_true",
        help="Насыпать данные в PostgreSQL перед замерами (схема должна существовать)",
    )
    return parser


async def _run_sqlite(args: argparse.Namespace, cfg: SyntheticConfig) -> dict[str, Any]:
    from app.db.database import connect, init_db

    if args.db:
        db_path = Path(args.db)
    else:
        db_path = Path(tempfile.mkdtemp(prefix="shield-bench-")) / "bench.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if args.db is None and db_path.exists():
        db_path.unlink()

    conn = await connect(db_path)
    try:
        await init_db(conn)
        print(f"Генерация: {data_profile(cfg)['approx_total_rows']} строк (примерно)…")
        pop = await populate_sqlite(conn, cfg, batch=args.batch)
        print(f"Вставлено: {pop.inserted} за {pop.elapsed_s:.1f} c")
        payload = await bench_reads(
            conn,
            kind="sqlite",
            profile=args.profile,
            iters=args.iters,
            warmup=args.warmup,
        )
        payload["data_profile"] = data_profile(cfg)
        payload["populate"] = pop.as_dict()
        return payload
    finally:
        await conn.close()


async def _run_pg(args: argparse.Namespace, cfg: SyntheticConfig) -> dict[str, Any]:
    if not args.dsn:
        return {
            "kind": "pg",
            "profile": args.profile,
            "skipped": True,
            "reason": "нет --dsn: PostgreSQL-профиль пропущен",
            "metrics": {},
            "sla": {},
        }
    try:
        import asyncpg  # type: ignore[import-not-found]
    except ImportError:
        return {
            "kind": "pg",
            "profile": args.profile,
            "skipped": True,
            "reason": "драйвер asyncpg не установлен: PostgreSQL-профиль пропущен",
            "metrics": {},
            "sla": {},
        }

    conn = await asyncpg.connect(args.dsn)
    try:
        if args.populate_pg:
            pop = await populate_pg(conn, cfg, batch=args.batch)
            print(f"Вставлено в PG: {pop.inserted} за {pop.elapsed_s:.1f} c")
        payload = await bench_reads(
            conn, kind="pg", profile=args.profile, iters=args.iters, warmup=args.warmup
        )
        return payload
    finally:
        await conn.close()


async def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI. Возвращает код выхода (1 при нарушении SLA)."""
    args = _build_parser().parse_args(argv)
    cfg = _config_for_args(args)

    if args.backend == "sqlite":
        payload = await _run_sqlite(args, cfg)
    else:
        payload = await _run_pg(args, cfg)

    _print_table(payload)
    if args.report == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif args.report == "md":
        print(_render_markdown(payload))

    if args.assert_sla and not payload.get("skipped"):
        failed = any(item.get("ok") is False for item in payload.get("sla", {}).values())
        if failed:
            print("SLA нарушен: p95 выше порога.", flush=True)
            return 1
    return 0


def _cli() -> None:
    raise SystemExit(asyncio.run(main()))


if __name__ == "__main__":
    _cli()
