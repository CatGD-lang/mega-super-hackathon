"""Обслуживание месячных партиций ``events`` и ретеншен данных.

``events`` партиционирована по ``created_at`` (unix-секунды, месяцы), а
``db/pg/schema.sql`` создаёт только ``events_default``. Месячные партиции
``events_YYYY_MM`` добивает ``app/db/pg/migrate.py:ensure_partitions``, но
только на несколько месяцев вперёд и лишь при вызове ``migrate()``. Этот
модуль даёт операции для регулярного cron-джоба:

* :func:`ensure_months` — создать недостающие месячные партиции (в том числе
  назад, чтобы «догнать» пропущенные месяцы);
* :func:`drop_old_partitions` — отцепить и удалить партиции старше горизонта
  хранения;
* :func:`purge_expired` — почистить ``update_dedup`` / ``action_outbox`` /
  ``portal_sessions``;
* :func:`run_maintenance` — все шаги под общим advisory-lock, чтобы два
  cron-процесса не создавали партиции одновременно.

Все функции принимают пул asyncpg (``open_pool``/``open_pg_bundle``) и
считают «сейчас» по UTC. Имена партиций — ``events_YYYY_MM``.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from app.db.pg.migrate import ensure_partitions, month_bounds, month_name

log = logging.getLogger(__name__)

#: Ключ advisory-lock обслуживания партиций (b"SHILDPT" как bigint).
#:
#: Отдельный неймспейс от ``MIGRATION_LOCK_KEY`` (b"SHIELD"): cron-обслуживание
#: и ``migrate()`` не должны блокировать друг друга без нужды, но два
#: экземпляра обслуживания — обязаны. Ключ укладывается в знаковый bigint.
PARTITION_LOCK_KEY = int.from_bytes(b"SHILDPT", "big")

#: Шаблон имени месячной партиции. ``events_default`` под него не попадает.
PARTITION_RE = re.compile(r"^events_(\d{4})_(\d{2})$")

#: Терминальные статусы ``action_outbox``: такие строки уже не выполнятся.
OUTBOX_TERMINAL_STATUSES = ("done", "failed", "dead")

#: Сколько месяцев назад добивать партиции по умолчанию.
DEFAULT_MONTHS_BACK = 1
#: Сколько месяцев вперёд держать партиции по умолчанию.
DEFAULT_MONTHS_AHEAD = 3
#: Горизонт хранения ``events`` (месяцев) для удаления старых партиций.
DEFAULT_KEEP_MONTHS = 12
#: TTL идемпотентности вебхуков: 48 часов.
DEFAULT_DEDUP_TTL_S = 172_800
#: Сколько хранить терминальные записи outbox: 7 суток.
DEFAULT_OUTBOX_KEEP_S = 604_800
#: Дополнительное время жизни истёкших portal-сессий: 0 — удалять сразу.
DEFAULT_SESSION_KEEP_S = 0


def _utc(now: float | int | None) -> datetime:
    """Привести ``now`` к aware-datetime UTC (по умолчанию — текущий момент)."""
    stamp = time.time() if now is None else float(now)
    return datetime.fromtimestamp(stamp, tz=timezone.utc)


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Сдвинуть (год, месяц) на ``delta`` месяцев (локальная копия хелпера)."""
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _month_start(year: int, month: int) -> float:
    """Unix-время начала месяца UTC."""
    return datetime(year, month, 1, tzinfo=timezone.utc).timestamp()


async def _monthly_partitions(conn: Any) -> list[str]:
    """Фактические месячные партиции ``events`` (без ``events_default``)."""
    rows = await conn.fetch(
        """
        SELECT c.relname AS name
        FROM pg_class c
        JOIN pg_inherits i ON i.inhrelid = c.oid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = 'events'
        ORDER BY c.relname
        """
    )
    return [row["name"] for row in rows if PARTITION_RE.match(row["name"])]


async def _ensure_months_conn(
    conn: Any,
    *,
    now: datetime,
    months_back: int,
    months_ahead: int,
) -> list[str]:
    """Реализация :func:`ensure_months` на готовом соединении."""
    back = max(0, int(months_back))
    ahead = max(0, int(months_ahead))
    existing = set(await _monthly_partitions(conn))

    expected: list[str] = []
    for delta in range(-back, ahead + 1):
        year, month = _shift_month(now.year, now.month, delta)
        expected.append(month_name(year, month))

    # Текущий и будущие месяцы создаёт штатный хелпер миграций.
    await ensure_partitions(conn, months_ahead=ahead, now=now.timestamp())
    # Пропущенные месяцы в прошлом он не умеет — зовём по одному.
    for delta in range(1, back + 1):
        year, month = _shift_month(now.year, now.month, -delta)
        await ensure_partitions(conn, months_ahead=0, now=_month_start(year, month))

    created = [name for name in expected if name not in existing]
    if created:
        log.info("pg partitions created: %s", ", ".join(created))
    return created


async def ensure_months(
    pool: Any,
    *,
    now: float | int | None = None,
    months_back: int = DEFAULT_MONTHS_BACK,
    months_ahead: int = DEFAULT_MONTHS_AHEAD,
) -> list[str]:
    """Добить недостающие месячные партиции ``events``.

    Создаёт месяцы от ``now - months_back`` до ``now + months_ahead``
    включительно (UTC). Возвращает только реально созданные имена в
    хронологическом порядке; повторный вызов на тех же аргументах — ``[]``.
    """
    stamp = _utc(now)
    async with pool.acquire() as conn:
        return await _ensure_months_conn(
            conn, now=stamp, months_back=months_back, months_ahead=months_ahead
        )


async def _drop_old_partitions_conn(
    conn: Any,
    *,
    now: datetime,
    keep_months: int,
    dry_run: bool,
) -> list[str]:
    """Реализация :func:`drop_old_partitions` на готовом соединении."""
    keep = max(0, int(keep_months))
    cutoff_year, cutoff_month = _shift_month(now.year, now.month, -keep)
    cutoff = _month_start(cutoff_year, cutoff_month)
    # Страховка: cutoff никогда не должен оказаться в будущем.
    cutoff = min(cutoff, now.timestamp())

    doomed: list[str] = []
    for name in await _monthly_partitions(conn):
        match = PARTITION_RE.match(name)
        if match is None:
            continue
        year, month = int(match.group(1)), int(match.group(2))
        _, end = month_bounds(year, month)
        # Партиция безопасна к удалению, только если её верхняя граница
        # (эксклюзивная) не позже cutoff: иначе в неё ещё может лечь строка.
        if end <= cutoff:
            doomed.append(name)

    if not doomed:
        return []
    if dry_run:
        log.info("pg partitions would drop: %s", ", ".join(doomed))
        return doomed

    for name in doomed:
        await conn.execute(f"ALTER TABLE events DETACH PARTITION {name}")
        await conn.execute(f"DROP TABLE IF EXISTS {name}")
        log.info("pg partition dropped: %s", name)
    return doomed


async def drop_old_partitions(
    pool: Any,
    *,
    now: float | int | None = None,
    keep_months: int = DEFAULT_KEEP_MONTHS,
    dry_run: bool = False,
) -> list[str]:
    """Удалить месячные партиции старше ``keep_months`` месяцев.

    Cutoff — начало месяца ``now - keep_months`` (UTC), но не позже ``now``.
    Партиция удаляется, только если её верхняя граница ``<= cutoff``, то есть
    в неё уже не может попасть новая строка. ``events_default`` и таблицы, чьи
    имена не совпадают с ``events_YYYY_MM``, не трогаются. При ``dry_run``
    только возвращает список имён-кандидатов.
    """
    stamp = _utc(now)
    async with pool.acquire() as conn:
        return await _drop_old_partitions_conn(
            conn, now=stamp, keep_months=keep_months, dry_run=dry_run
        )


async def _delete_count(conn: Any, sql: str, *params: Any) -> int:
    """Выполнить DELETE и вернуть число удалённых строк."""
    result = await conn.execute(sql, *params)
    try:
        return int(result.rsplit(" ", 1)[-1])
    except (ValueError, IndexError):  # pragma: no cover - неожиданный формат
        return 0


async def _purge_expired_conn(
    conn: Any,
    *,
    now: datetime,
    dedup_ttl_s: int,
    outbox_keep_s: int,
    session_keep_s: int,
) -> dict[str, int]:
    """Реализация :func:`purge_expired` на готовом соединении."""
    stamp = now.timestamp()

    dedup_cutoff = int(stamp - max(0, int(dedup_ttl_s)))
    dedup = await _delete_count(
        conn, "DELETE FROM update_dedup WHERE created_at < $1", dedup_cutoff
    )

    outbox_cutoff = int(stamp - max(0, int(outbox_keep_s)))
    placeholders = ", ".join(f"${i}" for i in range(2, 2 + len(OUTBOX_TERMINAL_STATUSES)))
    outbox = await _delete_count(
        conn,
        f"DELETE FROM action_outbox WHERE status IN ({placeholders}) AND updated_at < $1",
        outbox_cutoff,
        *OUTBOX_TERMINAL_STATUSES,
    )

    session_cutoff = int(stamp - max(0, int(session_keep_s)))
    sessions = await _delete_count(
        conn, "DELETE FROM portal_sessions WHERE expires_at <= $1", session_cutoff
    )

    purged = {
        "update_dedup": dedup,
        "action_outbox": outbox,
        "portal_sessions": sessions,
    }
    log.info(
        "pg purge: update_dedup=%s action_outbox=%s portal_sessions=%s",
        dedup,
        outbox,
        sessions,
    )
    return purged


async def purge_expired(
    pool: Any,
    *,
    now: float | int | None = None,
    dedup_ttl_s: int = DEFAULT_DEDUP_TTL_S,
    outbox_keep_s: int = DEFAULT_OUTBOX_KEEP_S,
    session_keep_s: int = DEFAULT_SESSION_KEEP_S,
) -> dict[str, int]:
    """Удалить просроченные служебные строки и вернуть счётчики по таблицам.

    * ``update_dedup`` — старше ``dedup_ttl_s`` (по ``created_at``);
    * ``action_outbox`` — терминальные (``done``/``failed``/``dead``) старше
      ``outbox_keep_s`` (по ``updated_at``). Активные ``pending``/``running``
      и строки с будущим ``next_attempt_at`` не удаляются;
    * ``portal_sessions`` — истёкшие (``expires_at <= now - session_keep_s``).
    """
    stamp = _utc(now)
    async with pool.acquire() as conn:
        return await _purge_expired_conn(
            conn,
            now=stamp,
            dedup_ttl_s=dedup_ttl_s,
            outbox_keep_s=outbox_keep_s,
            session_keep_s=session_keep_s,
        )


async def run_maintenance(
    pool: Any,
    *,
    now: float | int | None = None,
    months_back: int = DEFAULT_MONTHS_BACK,
    months_ahead: int = DEFAULT_MONTHS_AHEAD,
    keep_months: int = DEFAULT_KEEP_MONTHS,
    dry_run: bool = False,
    purge: bool = False,
) -> dict[str, Any]:
    """Полный цикл обслуживания под advisory-lock.

    Форма результата::

        {"skipped": False, "created": [...], "dropped": [...],
         "purged": {...}}

    Если лок занят другим процессом, возвращается
    ``{"skipped": True, "reason": "advisory_lock_busy", "created": [],
    "dropped": [], "purged": {}}`` без каких-либо изменений. ``dry_run``
    отключает удаление партиций и очистку строк; создание недостающих
    партиций (идемпотентное) выполняется всегда.
    """
    stamp = _utc(now)
    async with pool.acquire() as conn:
        acquired = await conn.fetchval("SELECT pg_try_advisory_lock($1)", PARTITION_LOCK_KEY)
        if not acquired:
            log.warning("pg partition maintenance skipped: advisory lock busy")
            return {
                "skipped": True,
                "reason": "advisory_lock_busy",
                "created": [],
                "dropped": [],
                "purged": {},
            }
        try:
            created = await _ensure_months_conn(
                conn, now=stamp, months_back=months_back, months_ahead=months_ahead
            )
            dropped = await _drop_old_partitions_conn(
                conn, now=stamp, keep_months=keep_months, dry_run=dry_run
            )
            purged = (
                await _purge_expired_conn(
                    conn,
                    now=stamp,
                    dedup_ttl_s=DEFAULT_DEDUP_TTL_S,
                    outbox_keep_s=DEFAULT_OUTBOX_KEEP_S,
                    session_keep_s=DEFAULT_SESSION_KEEP_S,
                )
                if purge and not dry_run
                else {}
            )
            return {"skipped": False, "created": created, "dropped": dropped, "purged": purged}
        finally:
            await conn.fetchval("SELECT pg_advisory_unlock($1)", PARTITION_LOCK_KEY)


__all__ = [
    "DEFAULT_DEDUP_TTL_S",
    "DEFAULT_KEEP_MONTHS",
    "DEFAULT_MONTHS_AHEAD",
    "DEFAULT_MONTHS_BACK",
    "DEFAULT_OUTBOX_KEEP_S",
    "DEFAULT_SESSION_KEEP_S",
    "OUTBOX_TERMINAL_STATUSES",
    "PARTITION_LOCK_KEY",
    "PARTITION_RE",
    "drop_old_partitions",
    "ensure_months",
    "purge_expired",
    "run_maintenance",
]
