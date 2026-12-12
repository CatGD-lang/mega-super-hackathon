"""Нагрузочный бенч приёма Telegram-webhook без сети.

Зачем
-----
Продовый ingress (``scripts/run_webhook.py``) отвечает Telegram сразу и только
раскладывает апдейты по очередям шардов: скорость ответа определяет, будет ли
Telegram повторять доставку. Этот бенч гоняет **реальный** ASGI-путь
(``app.transport.api.create_transport_app``: секрет, лимит тела, JSON, дедуп,
маршрутизация по шардам) через ``httpx.ASGITransport`` — без сокетов, uvicorn и
Telegram. Обработчик шардов подменён управляемой корутиной: она считает вызовы и
по желанию спит ``--handler-delay-ms``, поэтому меряется приём, а не скорость
Telegram.

Что считается
-------------
* updates/s и accepted/s;
* p50/p95/p99/max латентности HTTP-ответа (мс);
* коды/статусы ответов (``accepted``/``duplicate``/``503 rejected`` и т.п.);
* ``dispatched`` — вызовы обработчика шардов и число уникальных ``update_id``;
* ``duplicate_hits`` — ответы ``{"status": "duplicate"}``;
* backpressure — ответы 503 (очередь шарда переполнена, см. ``app/transport/api.py``);
* идемпотентность: каждый уникальный ``update_id`` доходит до шардов не более
  одного раза, дубли до обработчика не доходят.

CLI::

    python -m bench.load_webhook --updates 20000 --concurrency 16 \
        --dup-ratio 0.1 --handler-delay-ms 0 --dedup memory

Итог печатается JSON-документом; код возврата 1 — нарушена идемпотентность
(апдейт доставлен дважды/потерян без backpressure), иначе 0. Отклонённые с 503
апдейты не считаются потерей: их откатывает ``WebhookReceiver``, и в проде
Telegram повторит доставку.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from app.transport.api import SECRET_HEADER, create_transport_app
from app.transport.dedup import DedupStore, MemoryDedup, PgDedup, SqlDedup
from app.transport.shards import ShardRouter
from app.transport.webhook import UpdateEnvelope, WebhookReceiver
from bench.run import _percentile

logger = logging.getLogger("bench.load_webhook")

#: Бот, от имени которого генерируются апдейты (как в тестах транспорта).
DEFAULT_BOT_ID: Final[int] = 4242
#: Секрет webhook: с ним проверяется тот же путь, что в проде.
DEFAULT_SECRET: Final[str] = "bench-secret-token"
#: Бэкенды дедупликации, поддерживаемые бенчем.
DEDUP_MODES: Final[tuple[str, ...]] = ("memory", "sqlite", "pg")

#: Сколько ждать, пока воркеры шардов доберут очередь после прогона, с.
DEFAULT_DRAIN_TIMEOUT: Final[float] = 30.0
#: Разброс ``chat_id``: апдейты расходятся по всем шардам, а не в один.
CHAT_SPAN: Final[int] = 500
#: Длина ``chat_id``-базы: отрицательные id, как у групп Telegram.
CHAT_BASE: Final[int] = 1000


# ------------------------------------------------------------------ конфиг --


@dataclass(slots=True)
class LoadConfig:
    """Параметры прогона: из CLI или напрямую из теста."""

    updates: int = 5000
    concurrency: int = 8
    dup_ratio: float = 0.1
    handler_delay_ms: float = 0.0
    dedup: str = "memory"
    shards: int = 4
    queue_size: int = 2000
    workers_per_shard: int = 1
    seed: int = 42
    bot_id: int = DEFAULT_BOT_ID
    secret: str = DEFAULT_SECRET
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT

    def normalized(self) -> LoadConfig:
        """Проверить и привести значения к безопасным; ошибки — ``ValueError``."""
        self.updates = int(self.updates)
        self.concurrency = int(self.concurrency)
        self.shards = int(self.shards)
        self.queue_size = int(self.queue_size)
        self.workers_per_shard = int(self.workers_per_shard)
        self.bot_id = int(self.bot_id)
        self.dup_ratio = float(self.dup_ratio)
        self.handler_delay_ms = float(self.handler_delay_ms)
        self.drain_timeout = float(self.drain_timeout)

        if self.updates < 1:
            raise ValueError("--updates должен быть >= 1")
        if self.concurrency < 1:
            raise ValueError("--concurrency должен быть >= 1")
        if not 0.0 <= self.dup_ratio < 1.0:
            raise ValueError("--dup-ratio должен быть в [0, 1)")
        if self.handler_delay_ms < 0:
            raise ValueError("--handler-delay-ms должен быть >= 0")
        if self.dedup not in DEDUP_MODES:
            raise ValueError(f"--dedup: ожидается одно из {DEDUP_MODES}")
        if self.shards < 1 or self.queue_size < 1 or self.workers_per_shard < 1:
            raise ValueError("--shards, --queue-size и --workers-per-shard должны быть >= 1")
        if self.bot_id <= 0:
            raise ValueError("--bot-id должен быть > 0")
        return self

    def as_dict(self) -> dict[str, Any]:
        """Конфиг в JSON-совместимом виде (без секрета)."""
        return {
            "updates": self.updates,
            "concurrency": self.concurrency,
            "dup_ratio": self.dup_ratio,
            "handler_delay_ms": self.handler_delay_ms,
            "dedup": self.dedup,
            "shards": self.shards,
            "queue_size": self.queue_size,
            "workers_per_shard": self.workers_per_shard,
            "seed": self.seed,
            "bot_id": self.bot_id,
        }


def _plan_ids(updates: int, dup_ratio: float, rng: random.Random) -> list[int]:
    """Список ``update_id`` для отправки: уникальные + перемешанные дубли.

    Уникальные id идут подряд от 1, дубли выбираются из уже выданных. Порядок
    перемешивается: при параллельной отправке дубль может прийти раньше
    оригинала, и дедуп всё равно обязан пропустить id к обработчику ровно раз.
    """
    unique_count = max(1, round(updates * (1.0 - dup_ratio)))
    plan = list(range(1, unique_count + 1))
    dups = updates - unique_count
    if dups > 0:
        plan.extend(rng.choice(plan) for _ in range(dups))
    rng.shuffle(plan)
    return plan


def _build_update(update_id: int) -> dict[str, Any]:
    """Минимальный апдейт с сообщением: ``update_id`` + ``chat.id`` + текст."""
    chat_id = -(CHAT_BASE + update_id % CHAT_SPAN)
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": "supergroup"},
            "from": {"id": 42, "is_bot": False, "first_name": "Нагрузка"},
            "text": "проверка приёма webhook под нагрузкой",
        },
    }


# ------------------------------------------------------------- компоненты --


class CountingHandler:
    """Управляемый обработчик шардов: счётчик вызовов и опциональная задержка.

    Считает вызовы **до** ``sleep``, поэтому при переполнении очереди видно,
    сколько апдейтов реально дошло до обработки. ``per_id`` позволяет проверить,
    что один ``update_id`` не обработан дважды.
    """

    def __init__(self, delay_ms: float = 0.0) -> None:
        self.delay_ms = max(0.0, float(delay_ms))
        self.calls = 0
        self.per_id: dict[int, int] = {}

    async def __call__(self, envelope: UpdateEnvelope) -> None:
        """Обработать апдейт: учесть вызов и, если задано, подождать."""
        self.calls += 1
        self.per_id[envelope.update_id] = self.per_id.get(envelope.update_id, 0) + 1
        if self.delay_ms > 0:
            await asyncio.sleep(self.delay_ms / 1000.0)


_SCHEMA_SQLITE: Final[str] = (
    "CREATE TABLE IF NOT EXISTS update_dedup ("
    "bot_id INTEGER NOT NULL, "
    "update_id INTEGER NOT NULL, "
    "created_at INTEGER NOT NULL, "
    "PRIMARY KEY (bot_id, update_id))"
)


@asynccontextmanager
async def _dedup_backend(
    mode: str, tmpdir: str, bot_id: int = DEFAULT_BOT_ID
) -> AsyncIterator[DedupStore]:
    """Открыть бэкенд дедупликации на время прогона.

    ``memory`` — ``MemoryDedup`` (как в одном процессе ingress), ``sqlite`` —
    ``SqlDedup`` на временной БД без WAL: каждый апдейт = DELETE + INSERT +
    COMMIT, то есть честный fsync-путь SQLite. ``pg`` — ``PgDedup`` на пуле
    asyncpg (DSN из ``SHIELD_PG_DSN``): один round-trip и один commit на апдейт
    без промежуточного DELETE, как в продовом ingress.
    """
    if mode == "memory":
        yield MemoryDedup()
        return

    if mode == "pg":
        dsn = (os.environ.get("SHIELD_PG_DSN") or "").strip()
        if not dsn:
            raise RuntimeError("--dedup pg требует SHIELD_PG_DSN (см. PG-ENV.md)")
        from app.db.pg.pool import open_pool

        pool = await open_pool(dsn, min_size=1, max_size=8)
        try:
            yield PgDedup(pool)
        finally:
            # Только свои отметки: TRUNCATE на этом стенде занимает минуты.
            await pool.execute("DELETE FROM update_dedup WHERE bot_id = $1", bot_id)
            await pool.close()
        return

    import aiosqlite

    path = Path(tmpdir) / "dedup.db"
    conn = await aiosqlite.connect(path)
    await conn.execute(_SCHEMA_SQLITE)
    await conn.commit()
    try:
        yield SqlDedup(conn)
    finally:
        await conn.close()
        path.unlink(missing_ok=True)


async def _drive(
    client: httpx.AsyncClient,
    plan: list[int],
    *,
    concurrency: int,
    url: str,
    headers: dict[str, str],
) -> tuple[list[float], Counter[str], set[int], int]:
    """Прогнать план через ``concurrency`` воркеров и собрать сырые метрики.

    Возвращает латентности (мс), счётчик статусов, id, принятые в очередь, и
    число ответов «duplicate». Мутации общих структур безопасны: между ними нет
    ``await``, event loop один.
    """
    work: asyncio.Queue[int] = asyncio.Queue()
    for update_id in plan:
        work.put_nowait(update_id)

    latencies: list[float] = []
    status_counts: Counter[str] = Counter()
    accepted_ids: set[int] = set()
    duplicate_hits = 0

    async def worker() -> None:
        nonlocal duplicate_hits
        while True:
            try:
                update_id = work.get_nowait()
            except asyncio.QueueEmpty:
                return
            started = time.perf_counter()
            try:
                response = await client.post(url, json=_build_update(update_id), headers=headers)
            except Exception as exc:  # noqa: BLE001 - сбой должен попасть в отчёт
                latencies.append((time.perf_counter() - started) * 1000.0)
                status_counts[f"exception:{type(exc).__name__}"] += 1
                continue
            latencies.append((time.perf_counter() - started) * 1000.0)

            status = response.status_code
            if status == 200:
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                kind = body.get("status", "unknown") if isinstance(body, dict) else "unknown"
                status_counts[f"200_{kind}"] += 1
                if kind == "accepted":
                    accepted_ids.add(update_id)
                elif kind == "duplicate":
                    duplicate_hits += 1
            else:
                status_counts[str(status)] += 1

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return latencies, status_counts, accepted_ids, duplicate_hits


# ------------------------------------------------------------------ прогон --


@contextmanager
def _quiet_transport_logs(level: int = logging.ERROR) -> Iterator[None]:
    """Заглушить транспортные логи на время прогона и вернуть прежний уровень.

    ``run_bench`` — библиотечная функция (её зовут smoke-тесты), поэтому
    уровень логгера нельзя оставлять изменённым после выхода: иначе соседние
    тесты теряют INFO-записи ``app.transport.api`` из ``caplog``.
    """
    transport_logger = logging.getLogger("app.transport")
    previous = transport_logger.level
    transport_logger.setLevel(level)
    try:
        yield
    finally:
        transport_logger.setLevel(previous)


async def run_bench(cfg: LoadConfig) -> dict[str, Any]:
    """Прогнать нагрузку по конфигу и вернуть JSON-совместимый отчёт."""
    # api.py логирует каждый апдейт на INFO, а переполнение очереди — WARNING на
    # каждый отказ: при тысячах 503 это мегабайты вывода. Бенч сам считает
    # отказы, поэтому транспортные логи глушим до ERROR только на время прогона.
    with _quiet_transport_logs():
        return await _run_bench(cfg)


async def _run_bench(cfg: LoadConfig) -> dict[str, Any]:
    """Тело прогона; транспортные логи уже заглушены ``run_bench``."""
    cfg = cfg.normalized()

    rng = random.Random(cfg.seed)
    plan = _plan_ids(cfg.updates, cfg.dup_ratio, rng)
    unique_ids = set(plan)

    handler = CountingHandler(cfg.handler_delay_ms)
    router = ShardRouter(cfg.shards, queue_size=cfg.queue_size)
    url = f"/tg/{cfg.bot_id}/webhook"
    headers = {SECRET_HEADER: cfg.secret}

    with tempfile.TemporaryDirectory(prefix="shield-bench-") as tmpdir:
        async with _dedup_backend(cfg.dedup, tmpdir, cfg.bot_id) as dedup:
            receiver = WebhookReceiver(router, dedup, secret=cfg.secret)
            app = create_transport_app(receiver)
            await router.start(handler, workers_per_shard=cfg.workers_per_shard)
            transport = httpx.ASGITransport(app=app)
            started = time.perf_counter()
            try:
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://bench.local"
                ) as client:
                    latencies, status_counts, accepted_ids, duplicate_hits = await _drive(
                        client,
                        plan,
                        concurrency=cfg.concurrency,
                        url=url,
                        headers=headers,
                    )
            finally:
                elapsed = time.perf_counter() - started
                pending_at_end = sum(router.stats()["queue_sizes"])
                drain_started = time.perf_counter()
                await router.stop(timeout=cfg.drain_timeout)
                drain_s = time.perf_counter() - drain_started

    dispatched_ids = set(handler.per_id)
    duplicates_dispatched = handler.calls - len(dispatched_ids)
    accepted = len(accepted_ids)
    rejected = status_counts.get("503", 0) + status_counts.get("429", 0)
    unexpected_statuses = {
        key: count
        for key, count in status_counts.items()
        if key not in {"200_accepted", "200_duplicate", "503", "429"}
    }
    missing = unique_ids - dispatched_ids
    unexpected_ids = dispatched_ids - unique_ids

    ordered = sorted(latencies)
    latency = {
        "p50": round(_percentile(ordered, 50), 3),
        "p95": round(_percentile(ordered, 95), 3),
        "p99": round(_percentile(ordered, 99), 3),
        "max": round(ordered[-1], 3) if ordered else 0.0,
        "mean": round(sum(ordered) / len(ordered), 3) if ordered else 0.0,
        "n": len(ordered),
    }

    invariants = {
        # Один update_id — не более одного вызова обработчика.
        "each_update_dispatched_once": duplicates_dispatched == 0,
        # Обработчик видит только объявленные id.
        "no_unknown_updates": not unexpected_ids,
        # Всё, что принято в очередь, дошло до обработчика.
        "accepted_all_dispatched": accepted_ids == dispatched_ids,
        # Без backpressure не теряется ни один уникальный апдейт.
        "all_unique_dispatched_without_backpressure": rejected > 0 or missing == set(),
        # Никаких 400/401/500 и прочих неожиданных ответов.
        "only_expected_responses": not unexpected_statuses,
    }
    ok = all(invariants.values())

    return {
        "kind": "webhook",
        "config": cfg.as_dict(),
        "unique_updates": len(unique_ids),
        "elapsed_s": round(elapsed, 3),
        "drain_s": round(drain_s, 3),
        "throughput": {
            "attempts": len(plan),
            "updates_per_s": round(len(plan) / elapsed, 1) if elapsed > 0 else 0.0,
            "accepted_per_s": round(accepted / elapsed, 1) if elapsed > 0 else 0.0,
        },
        "latency_ms": latency,
        "status_counts": dict(sorted(status_counts.items())),
        "accepted": accepted,
        "duplicate_hits": duplicate_hits,
        "dispatched": handler.calls,
        "dispatch": {
            "calls": handler.calls,
            "unique_ids": len(dispatched_ids),
            "duplicates_dispatched": duplicates_dispatched,
            "max_per_id": max(handler.per_id.values(), default=0),
            "missing": len(missing),
            "unexpected": len(unexpected_ids),
        },
        "backpressure": {
            "rejected": rejected,
            "share": round(rejected / len(plan), 4) if plan else 0.0,
            "pending_at_end": pending_at_end,
            "dedup": cfg.dedup,
        },
        "invariants": invariants,
        "ok": ok,
    }


# -------------------------------------------------------------------- CLI --


def _build_parser() -> argparse.ArgumentParser:
    """Парсер CLI-флагов бенча."""
    parser = argparse.ArgumentParser(
        prog="load_webhook.py",
        description="Нагрузочный бенч приёма Telegram-webhook в процессе (без сети)",
    )
    parser.add_argument("--updates", type=int, default=5000, help="всего отправок (с дублями)")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="параллельных клиентов (обычно 1/4/8/16)",
    )
    parser.add_argument(
        "--dup-ratio",
        type=float,
        default=0.1,
        help="доля повторных update_id (0..1)",
    )
    parser.add_argument(
        "--handler-delay-ms",
        type=float,
        default=0.0,
        help="задержка обработчика шарда, мс (0/1/5)",
    )
    parser.add_argument(
        "--dedup",
        choices=DEDUP_MODES,
        default="memory",
        help="бэкенд дедупликации",
    )
    parser.add_argument("--shards", type=int, default=4, help="число шардов")
    parser.add_argument("--queue-size", type=int, default=2000, help="очередь на шард")
    parser.add_argument(
        "--workers-per-shard",
        type=int,
        default=1,
        help="воркеров на шард",
    )
    parser.add_argument("--seed", type=int, default=42, help="seed генератора плана")
    parser.add_argument("--bot-id", type=int, default=DEFAULT_BOT_ID, help="bot_id в пути")
    parser.add_argument("--secret", default=DEFAULT_SECRET, help="секрет webhook")
    parser.add_argument(
        "--log-level",
        default="WARNING",
        help="уровень логов процесса (по умолчанию WARNING)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI: прогнать бенч, напечатать JSON, вернуть код."""
    args = _build_parser().parse_args(argv)
    logging.basicConfig(level=str(args.log_level).upper())

    cfg = LoadConfig(
        updates=args.updates,
        concurrency=args.concurrency,
        dup_ratio=args.dup_ratio,
        handler_delay_ms=args.handler_delay_ms,
        dedup=args.dedup,
        shards=args.shards,
        queue_size=args.queue_size,
        workers_per_shard=args.workers_per_shard,
        seed=args.seed,
        bot_id=args.bot_id,
        secret=args.secret,
    )
    try:
        report = asyncio.run(run_bench(cfg))
    except ValueError as exc:
        print(f"ошибка: {exc}")  # noqa: T201 - CLI-вывод
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))  # noqa: T201 - CLI-вывод
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
