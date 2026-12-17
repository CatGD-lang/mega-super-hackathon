"""Нагрузочный харнесс чтений дашборда на async-пуле PostgreSQL.

Зачем отдельный файл
--------------------
``bench/run.py`` меряет **однопоточную** латентность горячих запросов на одном
соединении. Реальный дашборд работает иначе: пул ``asyncpg``
(``app/db/pg/pool.py``), десятки параллельных запросов из FastAPI, и узкое место
почти всегда не сам SQL, а ожидание соединения в пуле. Здесь воспроизводится
именно этот режим: N воркеров в одном event loop бьют по ``PgAnalyticsStore``
(``list_chats`` / ``list_events`` / ``dashboard_stats``) со смесью из CLI, а
харнесс считает rps, p50/p95/p99 по каждому типу запроса и суммарно, число
ошибок и состояние пула (занятые соединения, ожидание и удержание).

Безопасность
------------
Фаза нагрузки — **только ``SELECT``**: вызываются исключительно read-методы
``PgAnalyticsStore``. Запись есть только в фазе подготовки (``prepare_data``):
наполнение синтетикой (только если база пуста), проставление ``org_id`` и
построение роллапов ``chat_counters`` / ``stats_daily``. Без этого org-scoped
запросы вернули бы пустые страницы и замер ничего бы не значил.

CLI::

    python -m bench.load_pg --dsn $env:SHIELD_PG_DSN --rows 15000 --concurrency 8 `
        --duration 10 --mix 60/30/10 --report md

Без DSN печатается ``SKIP`` и код возврата 0: нагрузка — вещь опциональная.
``--rollups drop`` очищает роллапы — так меряется fallback-путь дашборда
(``COUNT(*)`` по истории) и видно, во что он обходится.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from app.db.pg.analytics import PgAnalyticsStore
from app.db.pg.pool import DEFAULT_MAX_SIZE, DEFAULT_MIN_SIZE, ENV_DSN, open_pool
from bench.run import SLA_MS, Stats, _percentile
from bench.synthetic import SyntheticConfig, data_profile, populate_pg

#: Типы чтений в порядке, в котором их задаёт ``--mix``.
OPS: Final[tuple[str, ...]] = ("list_chats", "list_events", "dashboard_stats")
#: Смесь по умолчанию: экран чатов 60%, журнал 30%, дашборд 10%.
DEFAULT_MIX: Final[str] = "60/30/10"
#: Сколько событий на чат генерируем, когда наполняем пустую базу.
EVENTS_PER_CHAT: Final[int] = 50
USERS_PER_CHAT: Final[int] = 20
BATCH: Final[int] = 1000
#: Таймаут запросов фазы подготовки: вставка и пересборка роллапов на медленном
#: диске легко переживают ``command_timeout`` пула (30 c), рассчитанный на
#: точечные чтения дашборда.
PREPARE_TIMEOUT: Final[float] = 600.0
#: Минимальная длительность прогона: короче — уже не замер, а дрожание.
MIN_DURATION: Final[float] = 0.1


# ------------------------------------------------------------------ конфиг --


def parse_mix(raw: str) -> dict[str, float]:
    """Разобрать ``--mix`` (``"60/30/10"``) в нормированные веса операций.

    Порядок чисел — как в :data:`OPS`. Ошибки разбора — ``ValueError``, чтобы
    argparse показал их как ошибку ключа, а не как падение посреди прогона.
    """
    parts = [chunk for chunk in raw.replace(",", "/").replace(":", "/").split("/") if chunk.strip()]
    if len(parts) != len(OPS):
        raise ValueError(f"ожидалось {len(OPS)} числа через '/' (list_chats/list_events/dashboard)")
    try:
        weights = [float(chunk) for chunk in parts]
    except ValueError as exc:
        raise ValueError(f"не число в --mix: {raw!r}") from exc
    if any(weight < 0 for weight in weights):
        raise ValueError(f"отрицательный вес в --mix: {raw!r}")
    total = sum(weights)
    if total <= 0:
        raise ValueError(f"нулевая сумма весов в --mix: {raw!r}")
    return {name: weight / total for name, weight in zip(OPS, weights, strict=True)}


@dataclass(slots=True)
class LoadConfig:
    """Параметры прогона (собираются из CLI или из теста напрямую)."""

    dsn: str
    concurrency: int = 8
    duration: float = 10.0
    mix: dict[str, float] = field(default_factory=lambda: parse_mix(DEFAULT_MIX))
    org_id: int = 1
    rows: int = 0
    seed: int = 42
    limit: int = 100
    pool_min: int = DEFAULT_MIN_SIZE
    pool_max: int = DEFAULT_MAX_SIZE
    command_timeout: float = 30.0
    warmup: float = 1.0
    rollups: str = "build"

    def normalized(self) -> LoadConfig:
        """Привести значения к безопасным (без нулевого параллелизма и т.п.)."""
        self.concurrency = max(1, int(self.concurrency))
        self.duration = max(MIN_DURATION, float(self.duration))
        self.pool_min = max(1, int(self.pool_min))
        self.pool_max = max(self.pool_min, int(self.pool_max))
        self.command_timeout = max(1.0, float(self.command_timeout))
        self.warmup = max(0.0, float(self.warmup))
        self.rows = max(0, int(self.rows))
        self.limit = max(1, min(500, int(self.limit)))
        return self

    def as_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "duration_s": round(self.duration, 3),
            "mix": {name: round(weight, 4) for name, weight in self.mix.items()},
            "org_id": self.org_id,
            "rows": self.rows,
            "seed": self.seed,
            "page_limit": self.limit,
            "pool_min": self.pool_min,
            "pool_max": self.pool_max,
            "command_timeout_s": round(self.command_timeout, 3),
            "warmup_s": round(self.warmup, 3),
            "rollups": self.rollups,
        }


# ------------------------------------------------- подготовка данных -------

#: Роллап по чатам: «дешёвый» путь ``list_chats``/``dashboard_stats``.
_COUNTERS_SQL: Final = """
    INSERT INTO chat_counters (
        chat_id, org_id, events_total, blocks_total, reviews_open,
        warnings_active, punishments_active, members_seen, staff_count,
        last_event_at, updated_at
    )
    SELECT c.chat_id, c.org_id,
           COALESCE(e.total, 0), COALESCE(e.blocks, 0), COALESCE(e.reviews, 0),
           COALESCE(w.n, 0), COALESCE(p.n, 0), COALESCE(u.n, 0), COALESCE(s.n, 0),
           e.last_at, $1
    FROM chats c
    LEFT JOIN (
        SELECT chat_id,
               count(*) AS total,
               count(*) FILTER (WHERE verdict = 'block') AS blocks,
               count(*) FILTER (
                   WHERE verdict = 'review' AND action NOT LIKE 'manual:%'
               ) AS reviews,
               max(created_at) AS last_at
        FROM events GROUP BY chat_id
    ) e ON e.chat_id = c.chat_id
    LEFT JOIN (
        SELECT chat_id, count(*) AS n FROM warnings
        WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > $1)
        GROUP BY chat_id
    ) w ON w.chat_id = c.chat_id
    LEFT JOIN (
        SELECT chat_id, count(*) AS n FROM punishments
        WHERE revoked_at IS NULL AND kind IN ('mute', 'ban')
          AND (until IS NULL OR until > $1)
        GROUP BY chat_id
    ) p ON p.chat_id = c.chat_id
    LEFT JOIN (
        SELECT chat_id, count(*) AS n FROM seen_users GROUP BY chat_id
    ) u ON u.chat_id = c.chat_id
    LEFT JOIN (
        SELECT chat_id, count(*) AS n FROM staff GROUP BY chat_id
    ) s ON s.chat_id = c.chat_id
"""

#: Суточный роллап ``(chat, org, day, verdict) -> cnt`` для ``dashboard_stats``.
_DAILY_SQL: Final = """
    INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt)
    SELECT chat_id, org_id,
           DATE '1970-01-01' + ((created_at / 86400)::int) AS day,
           verdict, count(*)
    FROM events GROUP BY 1, 2, 3, 4
"""

#: Таблицы с денормализованным ``org_id``: орг-скоуп чтений требует его заполнить.
_ORG_SCOPED_TABLES: Final[tuple[str, ...]] = ("chats", "events", "warnings", "punishments")

#: Синтетические ``chat_id`` (``bench.synthetic``): ``-1_000_000_000_000 - index``.
#: По этому признаку харнесс отличает свои строки от чужих и не трогает чужие.
_SYNTHETIC_CHAT_ID: Final[int] = -1_000_000_000_000

#: Таблицы, которые наполняет ``bench.synthetic`` (в порядке удаления).
_SYNTHETIC_TABLES: Final[tuple[str, ...]] = (
    "chat_counters",
    "stats_daily",
    "chat_rules",
    "staff",
    "immunities",
    "punishments",
    "warnings",
    "seen_users",
    "events",
    "chats",
)


def _synthetic_config(rows: int, seed: int) -> SyntheticConfig:
    """Синтетика под целевой объём: ``rows`` примерно равно числу событий."""
    chats = max(1, math.ceil(max(1, rows) / EVENTS_PER_CHAT))
    return SyntheticConfig(
        chats=chats,
        events_per_chat=EVENTS_PER_CHAT,
        users_per_chat=USERS_PER_CHAT,
        seed=seed,
        days=30,
    )


async def _only_synthetic(conn: Any) -> bool:
    """True, если в ``chats`` лежат только строки генератора (или пусто)."""
    value = await conn.fetchval("SELECT bool_and(chat_id <= $1) FROM chats", _SYNTHETIC_CHAT_ID)
    return value is not False


async def _clear_synthetic(conn: Any) -> None:
    """Удалить **только** синтетические строки (чужие данные не трогаем)."""
    for table in _SYNTHETIC_TABLES:
        await conn.execute(f"DELETE FROM {table} WHERE chat_id <= $1", _SYNTHETIC_CHAT_ID)


async def _ensure_schema(conn: Any) -> None:
    """Довести базу до версии, которую ждёт роллап (baseline + миграции).

    Harness может прийти на базу, созданную до ``004``: там ещё старый ключ
    ``stats_daily``, и upsert роллапа упадёт. Явный прогон мигратора делает
    подготовку детерминированной; на уже мигрированной базе это no-op.
    """
    from app.db.pg.migrate import MIGRATIONS_DIR, apply_schema
    from app.db.schema.versions import apply_registry, load_migrations

    await apply_schema(conn)
    await apply_registry(conn, load_migrations(MIGRATIONS_DIR))


async def _rebuild_rollups(conn: Any, *, rollups: str, now: int) -> dict[str, int]:
    """Пересобрать (``build``) или очистить (``drop``) роллапы дашборда."""
    await conn.execute("DELETE FROM chat_counters")
    await conn.execute("DELETE FROM stats_daily")
    if rollups == "drop":
        return {"chat_counters": 0, "stats_daily": 0}
    await conn.execute(_COUNTERS_SQL, now)
    await conn.execute(_DAILY_SQL)
    return {
        "chat_counters": int(await conn.fetchval("SELECT count(*) FROM chat_counters")),
        "stats_daily": int(await conn.fetchval("SELECT count(*) FROM stats_daily")),
    }


async def prepare_data(
    conn: Any, *, rows: int, org_id: int, seed: int, rollups: str
) -> dict[str, Any]:
    """Подготовить базу к замеру: синтетика (если пусто), ``org_id``, роллапы.

    Наполнение включается только для **пустой** базы: генератор детерминирован
    и выдаёт те же ``chat_id``, поэтому досыпать поверх чужих данных нельзя.
    Если база уже наполнена (оркестратор), ``--rows`` игнорируется и это видно
    в отчёте ключом ``seeded: false``.

    Работает на **отдельном соединении** (не из пула): у подготовки свои, куда
    более щедрые таймауты — на медленном диске массовая вставка и пересборка
    роллапов легко переживают ``command_timeout`` пула, рассчитанный на точечные
    запросы дашборда.
    """
    now = int(time.time())
    info: dict[str, Any] = {
        "rows_requested": rows,
        "org_id": org_id,
        "rollups": rollups,
        "seeded": False,
        "generated": None,
        "profile": None,
    }
    prepare_started = time.perf_counter()

    await _ensure_schema(conn)

    step = time.perf_counter()
    info["events_before"] = int(await conn.fetchval("SELECT count(*) FROM events"))
    chats_before = int(await conn.fetchval("SELECT count(*) FROM chats"))
    info["chats_before"] = chats_before
    info["reseeded"] = False
    if (
        rows > 0
        and chats_before > 0
        and info["events_before"] < rows
        and await _only_synthetic(conn)
    ):
        # Своя прошлая синтетика меньшего объёма: пересоздаём под запрошенный.
        # Чужие строки не трогаем — ``_only_synthetic`` это гарантирует.
        await _clear_synthetic(conn)
        chats_before = 0
        info["reseeded"] = True
    if rows > 0 and chats_before == 0:
        cfg = _synthetic_config(rows, seed)
        pop = await populate_pg(conn, cfg, batch=BATCH)
        info["seeded"] = True
        info["generated"] = pop.as_dict()
        info["profile"] = data_profile(cfg)
    seed_ms = (time.perf_counter() - step) * 1000.0

    step = time.perf_counter()
    adopted: dict[str, int] = {}
    for table in _ORG_SCOPED_TABLES:
        status = await conn.execute(f"UPDATE {table} SET org_id = $1 WHERE org_id IS NULL", org_id)
        adopted[table] = int(status.rsplit(" ", 1)[-1]) if status else 0
    info["adopted_rows"] = adopted
    adopt_ms = (time.perf_counter() - step) * 1000.0

    step = time.perf_counter()
    info["rollup_rows"] = await _rebuild_rollups(conn, rollups=rollups, now=now)
    rollups_ms = (time.perf_counter() - step) * 1000.0

    info["events_total"] = int(await conn.fetchval("SELECT count(*) FROM events"))
    info["chats_total"] = int(await conn.fetchval("SELECT count(*) FROM chats"))
    info["members_total"] = int(await conn.fetchval("SELECT count(*) FROM seen_users"))
    info["prepare_ms"] = {
        "seed": round(seed_ms, 1),
        "adopt": round(adopt_ms, 1),
        "rollups": round(rollups_ms, 1),
        "total": round((time.perf_counter() - prepare_started) * 1000.0, 1),
    }
    return info


# --------------------------------------------------------------- нагрузка --


class TimedPool:
    """Прокси над пулом ``asyncpg``: меряет ожидание и удержание соединения.

    ``PgAnalyticsStore`` берёт соединение через ``pool.acquire()``, поэтому обёртка
    даёт «db_pool_in_use»-подобные метрики без правок аналитики: сколько воркер
    ждал свободное соединение (``acquire_wait``) и сколько держал его под запрос
    (``hold``). Остальные методы пула проксируются как есть.
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self.wait_ms: list[float] = []
        self.hold_ms: list[float] = []

    @asynccontextmanager
    async def acquire(self) -> Any:
        """Выдать соединение, замерив ожидание входа и время удержания."""
        started = time.perf_counter()
        async with self._pool.acquire() as conn:
            got = time.perf_counter()
            self.wait_ms.append((got - started) * 1000.0)
            try:
                yield conn
            finally:
                self.hold_ms.append((time.perf_counter() - got) * 1000.0)

    def get_size(self) -> int:
        """Всего соединений в пуле (занятые + свободные)."""
        return int(self._pool.get_size())

    def get_idle_size(self) -> int:
        """Свободных соединений в пуле."""
        return int(self._pool.get_idle_size())

    def get_min_size(self) -> int:
        """Нижняя граница размера пула."""
        return int(self._pool.get_min_size())

    def get_max_size(self) -> int:
        """Верхняя граница размера пула."""
        return int(self._pool.get_max_size())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)


@dataclass(slots=True)
class _Samples:
    """Замеры одного типа запроса в одном воркере."""

    latencies: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    attempts: int = 0
    error_count: int = 0


def _readers(
    store: PgAnalyticsStore, *, org_id: int, now: int, limit: int = 100
) -> dict[str, Callable[[], Awaitable[Any]]]:
    """Горячие чтения дашборда: те же методы, что зовёт FastAPI."""
    return {
        "list_chats": lambda: store.list_chats(org_id=org_id, limit=limit, now=now),
        "list_events": lambda: store.list_events(org_id=org_id, limit=limit),
        "dashboard_stats": lambda: store.dashboard_stats(days=14, org_id=org_id, now=now),
    }


def _picker(mix: Mapping[str, float]) -> Callable[[], str]:
    """Выбор операции по весам: кумулятивные границы + один ``random()``."""
    names = [name for name in OPS if mix.get(name, 0.0) > 0.0]
    cumulative: list[float] = []
    acc = 0.0
    for name in names:
        acc += float(mix[name])
        cumulative.append(acc)
    total = acc or 1.0

    def pick() -> str:
        point = random.random() * total
        for name, edge in zip(names, cumulative, strict=True):
            if point <= edge:
                return name
        return names[-1]

    return pick


async def _worker(
    *,
    runners: Mapping[str, Callable[[], Awaitable[Any]]],
    pick: Callable[[], str],
    deadline: float,
    pool: TimedPool,
) -> tuple[dict[str, _Samples], list[int]]:
    """Крутить запросы до ``deadline`` и вернуть замеры + выборку занятости пула."""
    samples: dict[str, _Samples] = {name: _Samples() for name in runners}
    in_use: list[int] = []
    while True:
        if time.perf_counter() >= deadline:
            break
        op = pick()
        bucket = samples[op]
        bucket.attempts += 1
        started = time.perf_counter()
        try:
            await runners[op]()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - харнесс считает ошибки, а не падает
            bucket.error_count += 1
            if len(bucket.errors) < 3:
                bucket.errors.append(f"{type(exc).__name__}: {exc}")
            continue
        bucket.latencies.append((time.perf_counter() - started) * 1000.0)
        # Проба занятости пула после каждого успешного запроса — дешёвая (int).
        in_use.append(pool.get_size() - pool.get_idle_size())
    return samples, in_use


async def _warmup(runners: Mapping[str, Callable[[], Awaitable[Any]]], *, seconds: float) -> int:
    """Разогреть план запросов и кэши драйвера; в выборку не попадает."""
    done = 0
    started = time.perf_counter()
    while True:
        for runner in runners.values():
            await runner()
            done += 1
        if time.perf_counter() - started >= seconds:
            return done


async def _open_prepare_connection(dsn: str) -> Any:
    """Соединение для подготовки: щедрый ``command_timeout``, вне пула."""
    import asyncpg

    return await asyncpg.connect(
        dsn,
        command_timeout=PREPARE_TIMEOUT,
        server_settings={"application_name": "shield-bench"},
    )


async def run_load(cfg: LoadConfig) -> dict[str, Any]:
    """Подготовить базу, прогнать нагрузку и вернуть отчёт (dict)."""
    cfg = cfg.normalized()
    prepare_conn = await _open_prepare_connection(cfg.dsn)
    try:
        data = await prepare_data(
            prepare_conn, rows=cfg.rows, org_id=cfg.org_id, seed=cfg.seed, rollups=cfg.rollups
        )
    finally:
        await prepare_conn.close()

    pool = await open_pool(
        cfg.dsn,
        min_size=cfg.pool_min,
        max_size=cfg.pool_max,
        command_timeout=cfg.command_timeout,
    )
    try:
        timed = TimedPool(pool)
        store = PgAnalyticsStore(timed)
        runners = _readers(store, org_id=cfg.org_id, now=int(time.time()), limit=cfg.limit)
        warmup_ops = await _warmup(runners, seconds=cfg.warmup) if cfg.warmup > 0 else 0

        started = time.perf_counter()
        deadline = started + cfg.duration
        results = await asyncio.gather(
            *(
                _worker(runners=runners, pick=_picker(cfg.mix), deadline=deadline, pool=timed)
                for _ in range(cfg.concurrency)
            )
        )
        elapsed = time.perf_counter() - started

        merged: dict[str, _Samples] = {name: _Samples() for name in runners}
        in_use: list[int] = []
        for samples, worker_in_use in results:
            in_use.extend(worker_in_use)
            for name, bucket in samples.items():
                target = merged[name]
                target.latencies.extend(bucket.latencies)
                target.errors.extend(bucket.errors)
                target.attempts += bucket.attempts
                target.error_count += bucket.error_count

        return _build_report(
            cfg,
            data=data,
            elapsed=elapsed,
            samples=merged,
            timed=timed,
            in_use=in_use,
            warmup_ops=warmup_ops,
        )
    finally:
        await pool.close()


# ---------------------------------------------------------------- отчёт ----


def _stats(latencies: list[float]) -> Stats:
    """``Stats`` по выборке латентностей (мс); пустая выборка — нули."""
    ordered = sorted(latencies)
    if not ordered:
        return Stats(p50=0.0, p95=0.0, p99=0.0, mean=0.0, max=0.0, n=0)
    return Stats(
        p50=_percentile(ordered, 50),
        p95=_percentile(ordered, 95),
        p99=_percentile(ordered, 99),
        mean=sum(ordered) / len(ordered),
        max=ordered[-1],
        n=len(ordered),
    )


#: Границы корзин гистограммы, мс. Последняя корзина — «всё, что выше».
HIST_EDGES: Final[tuple[float, ...]] = (5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 1000.0)


def _histogram(latencies: list[float]) -> dict[str, int]:
    """Распределение латентностей по корзинам: видно «хвост», а не только p99.

    Нужно, чтобы отличить медленный SQL от разовых I/O-залипаний диска: у
    здорового чтения весь объём лежит в первых корзинах, а единичные секундные
    запросы видны в ``>1000``.
    """
    labels = [f"<={edge:g}" for edge in HIST_EDGES] + [f">{HIST_EDGES[-1]:g}"]
    buckets = dict.fromkeys(labels, 0)
    for value in latencies:
        for label, edge in zip(labels, HIST_EDGES, strict=False):
            if value <= edge:
                buckets[label] += 1
                break
        else:
            buckets[labels[-1]] += 1
    return buckets


def _share_over(latencies: list[float], limit_ms: float) -> float:
    """Доля замеров медленнее ``limit_ms`` (в процентах, 0..100)."""
    if not latencies:
        return 0.0
    over = sum(1 for value in latencies if value > limit_ms)
    return round(over * 100.0 / len(latencies), 2)


def _mask_dsn(dsn: str) -> str:
    """Скрыть пароль в DSN: отчёт может уехать в чат."""
    return re.sub(r"://([^:/@]+):([^@]+)@", r"://\1:***@", dsn)


def _mean(values: list[float]) -> float:
    """Среднее; пустая выборка — ноль."""
    return sum(values) / len(values) if values else 0.0


def _pool_payload(
    pool: TimedPool, cfg: LoadConfig, *, in_use: list[int], elapsed: float
) -> dict[str, Any]:
    """Метрики пула: занятость, ожидание входа, удержание соединения."""
    hold = sorted(pool.hold_ms)
    wait = sorted(pool.wait_ms)
    acquires = len(hold)
    return {
        "min_size": cfg.pool_min,
        "max_size": cfg.pool_max,
        "size": pool.get_size(),
        "idle": pool.get_idle_size(),
        "in_use_mean": round(_mean([float(value) for value in in_use]), 3),
        "in_use_max": max(in_use) if in_use else 0,
        "acquires": acquires,
        "acquires_per_s": round(acquires / elapsed, 2) if elapsed > 0 else 0.0,
        "acquire_wait_mean_ms": round(_mean(wait), 3),
        "acquire_wait_p95_ms": round(_percentile(wait, 95), 3),
        "hold_mean_ms": round(_mean(hold), 3),
        "hold_p95_ms": round(_percentile(hold, 95), 3),
    }


def _sla(p95_by_op: Mapping[str, float]) -> dict[str, Any]:
    """Сравнить p95 каждого типа запроса с SLA из ``bench.run``."""
    report: dict[str, Any] = {}
    for name, p95 in p95_by_op.items():
        limit = SLA_MS.get(name)
        if limit is None:
            report[name] = {"limit_ms": None, "p95_ms": round(p95, 3), "ok": None}
            continue
        report[name] = {
            "limit_ms": limit,
            "p95_ms": round(p95, 3),
            "ok": p95 <= limit,
        }
    return report


def _build_report(
    cfg: LoadConfig,
    *,
    data: Mapping[str, Any],
    elapsed: float,
    samples: Mapping[str, _Samples],
    timed: TimedPool,
    in_use: list[int],
    warmup_ops: int,
) -> dict[str, Any]:
    """Собрать машиночитаемый отчёт (стабильная структура — её ждёт тест)."""
    per_op: dict[str, Any] = {}
    all_latencies: list[float] = []
    errors_total = 0
    attempts_total = 0
    first_errors: list[str] = []
    for name in OPS:
        bucket = samples.get(name)
        if bucket is None or bucket.attempts == 0:
            continue
        stats = _stats(bucket.latencies)
        all_latencies.extend(bucket.latencies)
        errors_total += bucket.error_count
        attempts_total += bucket.attempts
        for message in bucket.errors[:2]:
            first_errors.append(f"{name}: {message}")
        per_op[name] = {
            "weight": round(cfg.mix.get(name, 0.0), 4),
            "attempts": bucket.attempts,
            "ops": stats.n,
            "rps": round(stats.n / elapsed, 2) if elapsed > 0 else 0.0,
            "errors": bucket.error_count,
            "share_over_100ms": _share_over(bucket.latencies, 100.0),
            "share_over_1s": _share_over(bucket.latencies, 1000.0),
            "histogram": _histogram(bucket.latencies),
            **stats.as_dict(),
        }

    total = _stats(all_latencies)
    return {
        "kind": "pg",
        "skipped": False,
        "dsn": _mask_dsn(cfg.dsn),
        "config": cfg.as_dict(),
        "data": dict(data),
        "warmup_ops": warmup_ops,
        "elapsed_s": round(elapsed, 3),
        "pool": _pool_payload(timed, cfg, in_use=in_use, elapsed=elapsed),
        "total": {
            "attempts": attempts_total,
            "ops": total.n,
            "errors": errors_total,
            "rps": round(total.n / elapsed, 2) if elapsed > 0 else 0.0,
            "share_over_100ms": _share_over(all_latencies, 100.0),
            "share_over_1s": _share_over(all_latencies, 1000.0),
            "histogram": _histogram(all_latencies),
            **total.as_dict(),
        },
        "per_op": per_op,
        "sla": _sla({name: payload["p95"] for name, payload in per_op.items()}),
        "error_samples": first_errors,
        "ok": errors_total == 0 and total.n > 0,
    }


def _render_markdown(payload: Mapping[str, Any]) -> str:
    """Человекочитаемый отчёт: суммарная строка + таблица по типам запросов."""
    config = payload["config"]
    pool = payload["pool"]
    total = payload["total"]
    mix = "/".join(f"{weight * 100:.0f}" for weight in config["mix"].values())
    lines = [
        "### Нагрузка чтений: PostgreSQL (asyncpg pool)",
        "",
        f"- параллелизм: **{config['concurrency']}**, длительность: {config['duration_s']} c, "
        f"mix (list_chats/list_events/dashboard): {mix}, страница: {config['page_limit']} строк",
        f"- пул: min={pool['min_size']} max={pool['max_size']}; "
        f"занято в среднем {pool['in_use_mean']} (макс {pool['in_use_max']})",
        f"- ожидание соединения: среднее {pool['acquire_wait_mean_ms']} мс, "
        f"p95 {pool['acquire_wait_p95_ms']} мс; удержание: среднее "
        f"{pool['hold_mean_ms']} мс, p95 {pool['hold_p95_ms']} мс",
        f"- суммарно: **{total['rps']} rps**, p50 {total['p50']} мс, "
        f"p95 {total['p95']} мс, p99 {total['p99']} мс, ошибок {total['errors']}; "
        f"медленнее 100 мс — {total['share_over_100ms']}%, медленнее 1 c — "
        f"{total['share_over_1s']}%",
        "",
        "| op | вес | ops | rps | p50, ms | p95, ms | p99, ms | max, ms "
        "| >100 мс, % | >1 c, % | ошибки | SLA p95 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, item in payload["per_op"].items():
        sla = payload["sla"].get(name, {})
        limit = sla.get("limit_ms")
        mark = "ok" if sla.get("ok") else ("FAIL" if sla.get("ok") is False else "-")
        limit_str = f"{limit:.0f} ({mark})" if limit is not None else "-"
        lines.append(
            f"| {name} | {item['weight'] * 100:.0f}% | {item['ops']} | {item['rps']} "
            f"| {item['p50']:.2f} | {item['p95']:.2f} | {item['p99']:.2f} "
            f"| {item['max']:.2f} | {item['share_over_100ms']:.1f} "
            f"| {item['share_over_1s']:.1f} | {item['errors']} | {limit_str} |"
        )
    data = payload["data"]
    lines += [
        "",
        f"Данные: {data.get('events_total')} событий, {data.get('chats_total')} чатов, "
        f"{data.get('members_total')} участников; "
        f"наполнение: {'да' if data.get('seeded') else 'нет (база уже была)'}; "
        f"роллапы: {data.get('rollups')}.",
    ]
    return "\n".join(lines)


def _print_table(payload: Mapping[str, Any]) -> None:
    """Короткая таблица в stdout (как в ``bench/run.py``)."""
    if payload.get("skipped"):
        print(f"SKIP: {payload.get('reason')}")
        return
    print(
        f"load_pg: concurrency={payload['config']['concurrency']} "
        f"duration={payload['elapsed_s']}c total_rps={payload['total']['rps']} "
        f"p95={payload['total']['p95']}ms errors={payload['total']['errors']}"
    )
    header = f"{'op':<18}{'ops':>7}{'rps':>9}{'p50':>9}{'p95':>9}{'p99':>9}{'err':>5}"
    print(header)
    for name, item in payload["per_op"].items():
        print(
            f"{name:<18}{item['ops']:>7}{item['rps']:>9.2f}{item['p50']:>9.2f}"
            f"{item['p95']:>9.2f}{item['p99']:>9.2f}{item['errors']:>5}"
        )


# ------------------------------------------------------------------- CLI ---


def _build_parser() -> argparse.ArgumentParser:
    """CLI харнесса: замер, смесь, пул и формат отчёта."""
    parser = argparse.ArgumentParser(
        prog="bench.load_pg",
        description=(
            "Нагрузочный харнесс чтений дашборда Phylax Chat Manager на async-пуле PostgreSQL. "
            "Фаза нагрузки — только SELECT."
        ),
    )
    parser.add_argument(
        "--dsn",
        default=(os.environ.get(ENV_DSN) or "").strip() or None,
        help=f"DSN PostgreSQL (по умолчанию из {ENV_DSN}); без DSN — SKIP",
    )
    parser.add_argument(
        "--rows",
        type=int,
        default=0,
        help="Целевой объём синтетики (примерно событий); наполняет только пустую базу",
    )
    parser.add_argument("--concurrency", type=int, default=8, help="Число воркеров (дефолт 8)")
    parser.add_argument("--duration", type=float, default=10.0, help="Длительность замера, с")
    parser.add_argument(
        "--mix",
        default=DEFAULT_MIX,
        help=f"Доли list_chats/list_events/dashboard_stats (дефолт {DEFAULT_MIX})",
    )
    parser.add_argument("--report", choices=("json", "md"), default=None, help="Формат отчёта")
    parser.add_argument("--out", default=None, help="Файл отчёта (иначе только stdout)")
    parser.add_argument("--org-id", type=int, default=1, help="Организация для org-scoped чтений")
    parser.add_argument("--pool-min", type=int, default=DEFAULT_MIN_SIZE, help="min_size пула")
    parser.add_argument("--pool-max", type=int, default=DEFAULT_MAX_SIZE, help="max_size пула")
    parser.add_argument(
        "--command-timeout",
        type=float,
        default=30.0,
        help="command_timeout пула, с (медленный диск/соседи — поднять)",
    )
    parser.add_argument("--warmup", type=float, default=1.0, help="Разогрев перед замером, с")
    parser.add_argument("--seed", type=int, default=42, help="Seed синтетики")
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Размер страницы list_chats/list_events (дефолт 100, как у дашборда)",
    )
    parser.add_argument(
        "--rollups",
        choices=("build", "drop"),
        default="build",
        help="build — с роллапами chat_counters/stats_daily, drop — fallback-путь дашборда",
    )
    return parser


def _skip(reason: str) -> dict[str, Any]:
    """Отчёт-заглушка: нагрузка не запускалась."""
    return {"kind": "pg", "skipped": True, "reason": reason, "ok": False}


def run_from_args(args: argparse.Namespace) -> LoadConfig:
    """Собрать :class:`LoadConfig` из разобранных аргументов."""
    return LoadConfig(
        dsn=(args.dsn or "").strip(),
        concurrency=args.concurrency,
        duration=args.duration,
        mix=parse_mix(args.mix),
        org_id=args.org_id,
        rows=args.rows,
        seed=args.seed,
        limit=args.limit,
        pool_min=args.pool_min,
        pool_max=args.pool_max,
        command_timeout=args.command_timeout,
        warmup=args.warmup,
        rollups=args.rollups,
    )


def _emit(payload: Mapping[str, Any], *, report: str | None, out: str | None) -> None:
    """Напечатать отчёт в выбранном формате и, если просили, сохранить в файл."""
    _print_table(payload)
    if payload.get("skipped"):
        return
    text = ""
    if report == "json":
        text = json.dumps(dict(payload), ensure_ascii=False, indent=2)
    elif report == "md":
        text = _render_markdown(payload)
    if text:
        print(text)
    if out:
        body = text or json.dumps(dict(payload), ensure_ascii=False, indent=2)
        Path(out).write_text(body + "\n", encoding="utf-8")


async def main(argv: list[str] | None = None) -> int:
    """Точка входа: 0 — замер (или SKIP) прошёл, 1 — не смогли подключиться."""
    args = _build_parser().parse_args(argv)
    if not (args.dsn or "").strip():
        _emit(_skip(f"нет DSN: задайте --dsn или {ENV_DSN}"), report=args.report, out=None)
        return 0
    try:
        import asyncpg  # noqa: F401 - проверка драйвера до запуска нагрузки
    except ImportError:
        _emit(_skip("драйвер asyncpg не установлен"), report=args.report, out=None)
        return 0

    try:
        payload = await run_load(run_from_args(args))
    except Exception as exc:  # noqa: BLE001 - CLI обязан вернуть код, а не трейсбек
        print(f"FAIL: {type(exc).__name__}: {exc}")
        return 1

    _emit(payload, report=args.report, out=args.out)
    return 0 if payload.get("ok") or payload["total"]["ops"] > 0 else 1


def _cli() -> None:
    raise SystemExit(asyncio.run(main()))


__all__ = [
    "DEFAULT_MIX",
    "LoadConfig",
    "OPS",
    "TimedPool",
    "main",
    "parse_mix",
    "prepare_data",
    "run_from_args",
    "run_load",
]


if __name__ == "__main__":
    _cli()
