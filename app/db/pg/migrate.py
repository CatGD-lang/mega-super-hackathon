"""Миграции PostgreSQL: базовый DDL, явные версии и партиции ``events``.

``db/pg/schema.sql`` — базовый DDL; его sha256 пишется в ``schema_migrations``.
Изменения после базовой схемы применяются из ``db/pg/migrations`` и ведут
собственные записи в том же ledger. Партиции ``events_YYYY_MM`` создаются
отдельно: в ``schema.sql`` есть только ``events_default`` как страховка для
строк вне известных диапазонов.

    from app.db.pg import migrate

    summary = await migrate()            # DSN из SHIELD_PG_DSN
    summary = await migrate(pool=pool)   # если пул уже открыт

Параллельные вызовы безопасны: DDL идёт под ``pg_advisory_lock`` на выделенном
соединении, второй процесс ждёт, а не ломает первый.
"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.pg.pool import PgPoolConfig, open_pool
from app.db.schema.versions import apply_registry, load_migrations

log = logging.getLogger(__name__)

#: Базовая схема и последующие миграции (пути от репозитория, не от cwd).
SCHEMA_PATH = Path(__file__).resolve().parents[3] / "db" / "pg" / "schema.sql"
MIGRATIONS_DIR = SCHEMA_PATH.parent / "migrations"
#: Ключ advisory-лока «миграция shield» (b"SHIELD" как bigint).
MIGRATION_LOCK_KEY = int.from_bytes(b"SHIELD", "big")
#: Строка версии схемы в ``schema_migrations`` (DDL идёт одним файлом).
SCHEMA_VERSION = "schema"
#: Сколько месяцев вперёд держим партиции ``events``.
DEFAULT_MONTHS_AHEAD = 3
#: Миграция ждёт advisory-лок и катит весь DDL: это дольше обычного запроса,
#: поэтому дефолтных 30 с пула мало (на медленном диске/при конкуренции
#: ``migrate()`` падал с ``TimeoutError`` вместо того, чтобы дождаться).
MIGRATION_COMMAND_TIMEOUT = 180.0


def read_schema(schema_path: str | Path | None = None) -> str:
    """Прочитать DDL-файл (по умолчанию ``db/pg/schema.sql``)."""
    path = Path(schema_path) if schema_path is not None else SCHEMA_PATH
    return path.read_text(encoding="utf-8")


def schema_checksum(schema_path: str | Path | None = None) -> str:
    """sha256 содержимого DDL-файла (hex) — то же значение, что в БД."""
    return hashlib.sha256(read_schema(schema_path).encode("utf-8")).hexdigest()


async def apply_schema(conn: Any, *, schema_path: str | Path | None = None) -> None:
    """Накатить всю схему и записать версию/checksum в ``schema_migrations``.

    DDL идемпотентен (``IF NOT EXISTS``), поэтому повторный вызов безопасен;
    строка версии обновляется (``ON CONFLICT (version) DO UPDATE``), чтобы
    ``applied_at`` отражал последнюю успешную накатку.
    """
    sql = read_schema(schema_path)
    checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
    async with conn.transaction():
        await conn.execute(sql)
        await conn.execute(
            """
            INSERT INTO schema_migrations (version, applied_at, checksum)
            VALUES ($1, $2, $3)
            ON CONFLICT (version) DO UPDATE
               SET applied_at = EXCLUDED.applied_at,
                   checksum   = EXCLUDED.checksum
            """,
            SCHEMA_VERSION,
            int(time.time()),
            checksum,
        )
    log.debug("pg schema applied: checksum=%s", checksum[:12])


def month_bounds(year: int, month: int) -> tuple[int, int]:
    """Unix-границы месяца UTC: ``(начало месяца, начало следующего)``."""
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def month_name(year: int, month: int) -> str:
    """Имя месячной партиции: ``events_YYYY_MM``."""
    return f"events_{year:04d}_{month:02d}"


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Сдвинуть (год, месяц) на ``delta`` месяцев."""
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


async def ensure_partitions(
    conn: Any,
    *,
    months_ahead: int = DEFAULT_MONTHS_AHEAD,
    now: float | None = None,
) -> list[str]:
    """Создать партиции ``events`` с текущего месяца на ``months_ahead`` вперёд.

    Возвращает имена (``events_YYYY_MM``) в хронологическом порядке — и
    созданные сейчас, и уже существовавшие: повторный вызов ничего не ломает.
    Границы считаются в UTC по первому числу месяца, 00:00:00.
    """
    stamp = datetime.fromtimestamp(time.time() if now is None else float(now), tz=timezone.utc)
    names: list[str] = []
    async with conn.transaction():
        for delta in range(max(0, months_ahead) + 1):
            year, month = _shift_month(stamp.year, stamp.month, delta)
            name = month_name(year, month)
            start, end = month_bounds(year, month)
            # Имя партиции — из кода (цифры/подчёркивания), параметры в DDL нельзя.
            await conn.execute(
                f"CREATE TABLE IF NOT EXISTS {name} "
                f"PARTITION OF events FOR VALUES FROM ({start}) TO ({end})"
            )
            names.append(name)
    log.debug("pg partitions ensured: %s", ", ".join(names))
    return names


async def migrate(dsn: str | None = None, *, pool: Any = None) -> dict[str, Any]:
    """Накатить базовую схему, версии и партиции; вернуть сводку.

    Пул берётся готовым (``pool=``) либо создаётся сам: DSN из аргумента или из
    ``SHIELD_PG_DSN``. Самосозданный пул закрывается на выходе.
    """
    registry = load_migrations(MIGRATIONS_DIR)
    own_pool = pool is None
    target = pool
    if target is None:
        target = await open_pool(
            dsn or PgPoolConfig.from_env().dsn, command_timeout=MIGRATION_COMMAND_TIMEOUT
        )
    try:
        async with target.acquire() as conn:
            # Лок берётся на сессии пула и живёт до явного unlock в finally:
            # второй migrate() дождётся первого, а не полезет в DDL параллельно.
            await conn.fetchval("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_KEY)
            try:
                await apply_schema(conn)
                await apply_registry(conn, registry)
                partitions = await ensure_partitions(conn)
            finally:
                await conn.fetchval("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_KEY)
        log.info("pg migrate done: %s partitions", len(partitions))
        return {"schema_checksum": schema_checksum(), "partitions": partitions}
    finally:
        if own_pool:
            await target.close()


__all__ = [
    "DEFAULT_MONTHS_AHEAD",
    "MIGRATION_COMMAND_TIMEOUT",
    "MIGRATION_LOCK_KEY",
    "SCHEMA_PATH",
    "SCHEMA_VERSION",
    "apply_schema",
    "ensure_partitions",
    "migrate",
    "month_bounds",
    "month_name",
    "read_schema",
    "schema_checksum",
]
