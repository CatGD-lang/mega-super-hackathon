"""Preflight-проверка перед cutover демо-SQLite -> PostgreSQL.

Смысл: переключение ``SHIELD_STORE=pg`` не должно делаться «на глаз». Скрипт
проверяет окружение, DSN, схему PG (опционально, через asyncpg) и демо-данные
источника, печатает таблицу ``ok / warn / fail / skip`` и возвращает код:

* ``0`` - блокеров нет, переключать можно;
* ``1`` - есть блокеры (``fail``).

Примеры::

    python scripts/check_cutover.py                 # полный отчёт (env + схема)
    python scripts/check_cutover.py --skip-db       # без подключения к PostgreSQL
    python scripts/check_cutover.py --json          # машинный вывод
    python scripts/check_cutover.py --dsn "$DSN" --sqlite data/bot.db

Проверки не ходят в сеть, кроме ``check_schema``: она подключается к PG, только
если задан ``SHIELD_PG_DSN`` и не указан ``--skip-db``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"

# Статусы, которые считаются блокерами cutover.
BLOCKING = (STATUS_FAIL,)

# --- имена чеков (держат ширину 20 символов в отчётной строке) ---------------
CHECK_STORE = "env.store"
CHECK_DSN = "env.dsn"
CHECK_REDIS = "env.redis"
CHECK_AI = "ai.config"
CHECK_DSN_PARSE = "dsn.parse"
CHECK_DSN_HOST = "dsn.host"
CHECK_SCHEMA = "db.schema"
CHECK_PARTITIONS = "db.partitions"
CHECK_KEY_TABLES = "db.key_tables"
CHECK_DATA = "data.source"

# Все имена, которые могут появиться в отчёте (для проверок полноты таблицы).
ALL_CHECKS = (
    CHECK_STORE,
    CHECK_DSN,
    CHECK_REDIS,
    CHECK_AI,
    CHECK_DSN_PARSE,
    CHECK_DSN_HOST,
    CHECK_DATA,
    CHECK_SCHEMA,
    CHECK_PARTITIONS,
    CHECK_KEY_TABLES,
)

# --- константы требований ---------------------------------------------------
MIN_TABLES = 28
PARTITIONED_TABLE = "events"
REQUIRED_TABLES = ("events", "chat_counters", "stats_daily", "action_outbox")
PG_SCHEMES = frozenset({"postgres", "postgresql", "postgresql+asyncpg"})
REDIS_SCHEMES = ("redis://", "rediss://")
DEFAULT_PG_PORT = 5432
DEFAULT_SQLITE_PATH = Path("data/bot.db")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
TRUE_VALUES = frozenset({"1", "true", "yes", "on", "да"})

SQL_COUNT_TABLES = """
SELECT count(*)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
"""

SQL_PARTITIONED = """
SELECT count(*)
FROM pg_partitioned_table p
JOIN pg_class c ON c.oid = p.partrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname = $1
"""

SQL_KEY_TABLES = """
SELECT c.relname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND c.relname = ANY($1::text[])
"""

# Пароль в URL: ``scheme://user:pass@host`` -> ``scheme://user:***@host``.
_PASSWORD_RE = re.compile(r"(?P<head>//[^@/\s]*):(?P<password>[^@/\s]*)@")


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Итог одной проверки: имя, статус и короткая расшифровка."""

    check: str
    status: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        """Представление для ``--json``."""
        return {"check": self.check, "status": self.status, "detail": self.detail}


def mask_dsn(dsn: str) -> str:
    """Скрыть пароль в DSN/URL: ``user:pass@`` -> ``user:***@``."""
    if not dsn:
        return ""
    return _PASSWORD_RE.sub(lambda match: f"{match.group('head')}:***@", dsn)


def format_line(result: CheckResult) -> str:
    """Стабильный формат строки отчёта: ``{status:<4} {check:<20} {detail}``."""
    return f"{result.status:<4} {result.check:<20} {result.detail}"


def _ok(check: str, detail: str) -> CheckResult:
    return CheckResult(check, STATUS_OK, detail)


def _warn(check: str, detail: str) -> CheckResult:
    return CheckResult(check, STATUS_WARN, detail)


def _fail(check: str, detail: str) -> CheckResult:
    return CheckResult(check, STATUS_FAIL, detail)


def _skip(check: str, detail: str) -> CheckResult:
    return CheckResult(check, STATUS_SKIP, detail)


def _env_value(env: Mapping[str, str], key: str) -> str:
    return str(env.get(key) or "").strip()


def _is_number(raw: str) -> bool:
    try:
        float(raw)
    except (TypeError, ValueError):
        return False
    return True


# --- 1. окружение -----------------------------------------------------------
def check_env(env: Mapping[str, str]) -> list[CheckResult]:
    """Проверить переменные окружения перед включением ``SHIELD_STORE=pg``."""
    results: list[CheckResult] = []

    store = (_env_value(env, "SHIELD_STORE") or "sqlite").lower()
    if store == "pg":
        results.append(_ok(CHECK_STORE, "SHIELD_STORE=pg (боевой режим)"))
    elif store == "sqlite":
        results.append(_ok(CHECK_STORE, "SHIELD_STORE=sqlite (демо, cutover не нужен)"))
    else:
        results.append(_warn(CHECK_STORE, f"неизвестное SHIELD_STORE={store!r}: будет sqlite"))

    dsn = _env_value(env, "SHIELD_PG_DSN")
    if store == "pg":
        if dsn:
            results.append(_ok(CHECK_DSN, mask_dsn(dsn)))
        else:
            results.append(_fail(CHECK_DSN, "SHIELD_STORE=pg без SHIELD_PG_DSN"))
    elif dsn:
        results.append(_ok(CHECK_DSN, f"DSN задан заранее: {mask_dsn(dsn)}"))
    else:
        results.append(_skip(CHECK_DSN, "DSN не нужен для sqlite"))

    results.append(check_redis(env))
    results.append(check_ai(env))
    return results


def check_redis(env: Mapping[str, str]) -> CheckResult:
    """URL Redis (если задан) обязан быть со схемой ``redis://``."""
    url = _env_value(env, "SHIELD_REDIS_URL") or _env_value(env, "REDIS_URL")
    if not url:
        return _skip(CHECK_REDIS, "не задан: кеш в памяти процесса")
    if not url.startswith(REDIS_SCHEMES):
        return _fail(CHECK_REDIS, f"URL без схемы redis://: {mask_dsn(url)[:40]}")
    return _ok(CHECK_REDIS, mask_dsn(url))


def check_ai(env: Mapping[str, str]) -> CheckResult:
    """``AI_ENABLED`` по умолчанию ``false``; при ``true`` нужны base_url, модель, бюджет."""
    raw = (_env_value(env, "AI_ENABLED") or "false").lower()
    if raw not in TRUE_VALUES:
        return _ok(CHECK_AI, "AI_ENABLED=false (по умолчанию)")

    missing: list[str] = []
    if not _env_value(env, "AI_BASE_URL"):
        missing.append("AI_BASE_URL")
    if not (_env_value(env, "AI_MODEL_CHEAP") or _env_value(env, "AI_MODEL_STRONG")):
        missing.append("AI_MODEL_CHEAP/AI_MODEL_STRONG")

    budget = _env_value(env, "AI_BUDGET_USD")
    if not budget:
        missing.append("AI_BUDGET_USD")
    elif not _is_number(budget):
        return _warn(CHECK_AI, f"AI_BUDGET_USD не число: {budget!r}")

    if missing:
        # Не блокер: LLM деградирует мягко (см. app/analysis/llm/router.py).
        return _warn(CHECK_AI, "AI включён, но не заданы: " + ", ".join(missing))
    return _ok(CHECK_AI, f"включён, бюджет ${budget}")


# --- 2. DSN -----------------------------------------------------------------
def parse_dsn(dsn: str) -> tuple[str, int, str]:
    """Разобрать DSN без подключения: ``(host, port, dbname)``.

    Бросает ``ValueError``, если схема не PostgreSQL, нет host или пустой dbname.
    """
    try:
        parts = urlsplit(dsn)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"DSN не разбирается: {exc}") from exc

    if parts.scheme not in PG_SCHEMES:
        raise ValueError(f"схема {parts.scheme or '—'} не PostgreSQL")
    host = parts.hostname or ""
    if not host:
        raise ValueError("не указан host")
    dbname = (parts.path or "").lstrip("/")
    if not dbname:
        raise ValueError("пустой dbname")
    return host, int(port or DEFAULT_PG_PORT), dbname


def check_dsn(dsn: str) -> list[CheckResult]:
    """Проверить DSN: разбор, непустой dbname, предупреждение про localhost."""
    dsn = (dsn or "").strip()
    if not dsn:
        return [_skip(CHECK_DSN_PARSE, "DSN не задан"), _skip(CHECK_DSN_HOST, "DSN не задан")]
    try:
        host, port, dbname = parse_dsn(dsn)
    except ValueError as exc:
        return [_fail(CHECK_DSN_PARSE, str(exc)), _skip(CHECK_DSN_HOST, "DSN не разобран")]

    parse_result = _ok(CHECK_DSN_PARSE, f"{host}:{port}/{dbname}")
    if host in LOCAL_HOSTS:
        host_result = _warn(CHECK_DSN_HOST, f"host={host} — локальная БД, прод обычно не тут")
    else:
        host_result = _ok(CHECK_DSN_HOST, f"host={host}")
    return [parse_result, host_result]


# --- 3. схема PostgreSQL (async, опционально) -------------------------------
async def check_schema(pool: Any) -> list[CheckResult]:
    """Проверить схему через пул asyncpg: число таблиц, партиции, ключевые таблицы."""
    try:
        async with pool.acquire() as conn:
            total = int(await conn.fetchval(SQL_COUNT_TABLES) or 0)
            partitioned = int(await conn.fetchval(SQL_PARTITIONED, PARTITIONED_TABLE) or 0)
            rows = await conn.fetch(SQL_KEY_TABLES, list(REQUIRED_TABLES))
    except Exception as exc:  # любая ошибка драйвера/сети = блокер, а не падение
        return [_fail(CHECK_SCHEMA, f"нет подключения: {type(exc).__name__}: {exc}"[:120])]

    if total >= MIN_TABLES:
        results = [_ok(CHECK_SCHEMA, f"таблиц {total} (нужно ≥{MIN_TABLES})")]
    else:
        results = [
            _fail(
                CHECK_SCHEMA,
                f"таблиц {total}, нужно ≥{MIN_TABLES}: накати db/pg/schema.sql",
            )
        ]

    if partitioned:
        results.append(_ok(CHECK_PARTITIONS, f"{PARTITIONED_TABLE} партиционирована по created_at"))
    else:
        results.append(_fail(CHECK_PARTITIONS, f"{PARTITIONED_TABLE} не партиционирована"))

    present = {str(row["relname"]) for row in rows}
    missing = [name for name in REQUIRED_TABLES if name not in present]
    if missing:
        results.append(_fail(CHECK_KEY_TABLES, "нет таблиц: " + ", ".join(missing)))
    else:
        results.append(_ok(CHECK_KEY_TABLES, "на месте: " + ", ".join(REQUIRED_TABLES)))
    return results


async def _open_pool(dsn: str) -> Any:
    """Открыть пул asyncpg (импорт ленивый: без ``--skip-db`` он и не нужен)."""
    import asyncpg

    return await asyncpg.create_pool(dsn, min_size=1, max_size=2, timeout=5.0)


async def _close_pool(pool: Any) -> None:
    close = getattr(pool, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 - закрытие не должно ломать отчёт
        return


# --- 4. источник демо-данных (SQLite) ---------------------------------------
def _sqlite_count(conn: sqlite3.Connection, query_from: str) -> int | None:
    """``SELECT count(*)`` по «FROM ...»; ``None``, если таблицы нет."""
    try:
        row = conn.execute(f"SELECT count(*) FROM {query_from}").fetchone()  # noqa: S608
    except sqlite3.Error:
        return None
    return int(row[0] or 0) if row else None


def _fmt_count(value: int | None) -> str:
    return "нет таблицы" if value is None else str(value)


def check_data(sqlite_path: str | Path | None) -> list[CheckResult]:
    """Отчёт «что лежит в источнике»: строки chats/events/карантина в SQLite-демо."""
    if not sqlite_path:
        return [_skip(CHECK_DATA, "путь к SQLite не задан (--sqlite)")]
    path = Path(sqlite_path)
    if not path.exists():
        return [_warn(CHECK_DATA, f"файл не найден: {path}")]

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        chats = _sqlite_count(conn, "chats")
        events = _sqlite_count(conn, "events")
        quarantine = _sqlite_count(conn, "events WHERE action = 'quarantine'")
    except sqlite3.Error as exc:
        return [_warn(CHECK_DATA, f"не открывается: {exc}"[:120])]
    finally:
        if conn is not None:
            conn.close()

    detail = (
        f"{path.name}: chats={_fmt_count(chats)} events={_fmt_count(events)} "
        f"карантин={_fmt_count(quarantine)}"
    )
    if not events:
        return [_warn(CHECK_DATA, f"{detail} — переносить нечего")]
    return [_ok(CHECK_DATA, detail)]


# --- сборка отчёта ----------------------------------------------------------
def _effective_env(env: Mapping[str, str], dsn: str | None) -> dict[str, str]:
    """Окружение с учётом ``--dsn`` (флаг перекрывает переменную)."""
    merged = {key: str(value) for key, value in env.items()}
    if dsn is not None:
        merged["SHIELD_PG_DSN"] = dsn
    return merged


async def collect(
    env: Mapping[str, str],
    *,
    dsn: str | None = None,
    sqlite: str | Path | None = None,
    skip_db: bool = False,
    open_pool: Callable[[str], Any] | None = None,
) -> list[CheckResult]:
    """Собрать полный набор чеков: env -> DSN -> источник -> схема PG."""
    values = _effective_env(env, dsn)
    real_dsn = _env_value(values, "SHIELD_PG_DSN")

    results: list[CheckResult] = [*check_env(values), *check_dsn(real_dsn)]
    source = sqlite if sqlite is not None else (_env_value(values, "DATABASE_PATH") or None)
    results.extend(check_data(source or DEFAULT_SQLITE_PATH))

    if skip_db:
        results.append(_skip(CHECK_SCHEMA, "пропущено (--skip-db)"))
        return results
    if not real_dsn:
        results.append(_skip(CHECK_SCHEMA, "пропущено: нет SHIELD_PG_DSN"))
        return results

    try:
        parse_dsn(real_dsn)
    except ValueError:
        results.append(_skip(CHECK_SCHEMA, "пропущено: DSN не разобран"))
        return results

    factory = open_pool or _open_pool
    pool: Any = None
    try:
        pool = await factory(real_dsn)
        results.extend(await check_schema(pool))
    except Exception as exc:  # noqa: BLE001 - не смогли подключиться = блокер
        results.append(_fail(CHECK_SCHEMA, f"нет подключения: {type(exc).__name__}"[:120]))
    finally:
        if pool is not None:
            await _close_pool(pool)
    return results


def summarize(results: Sequence[CheckResult]) -> tuple[int, int, str]:
    """Посчитать блокеры/предупреждения и вердикт одной строкой."""
    blockers = sum(1 for item in results if item.status in BLOCKING)
    warnings = sum(1 for item in results if item.status == STATUS_WARN)
    if blockers:
        return blockers, warnings, f"есть блокеры ({blockers})"
    return 0, warnings, "можно переключать"


def render_text(results: Sequence[CheckResult]) -> str:
    """Человекочитаемый отчёт: шапка, таблица чеков, итог."""
    lines = ["preflight cutover SQLite -> PostgreSQL", "-" * 68]
    lines.extend(format_line(item) for item in results)
    lines.append("-" * 68)
    blockers, warnings, verdict = summarize(results)
    lines.append(f"ИТОГ: {verdict}; предупреждений: {warnings}")
    return "\n".join(lines)


def render_json(results: Sequence[CheckResult]) -> str:
    """Машинный отчёт для CI/оркестратора."""
    blockers, warnings, verdict = summarize(results)
    payload = {
        "verdict": verdict,
        "blockers": blockers,
        "warnings": warnings,
        "checks": [item.as_dict() for item in results],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    """Аргументы CLI."""
    parser = argparse.ArgumentParser(
        prog="check_cutover",
        description="Preflight-проверка перед переключением SHIELD_STORE=pg",
    )
    parser.add_argument("--json", action="store_true", help="машинный вывод (JSON)")
    parser.add_argument("--skip-db", action="store_true", help="не подключаться к PostgreSQL")
    parser.add_argument("--dsn", default=None, help="DSN PostgreSQL (иначе SHIELD_PG_DSN)")
    parser.add_argument("--sqlite", default=None, help="путь к SQLite-демо (иначе DATABASE_PATH)")
    return parser


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Точка входа: 0 - блокеров нет, 1 - есть блокеры."""
    args = build_parser().parse_args(argv)
    values = dict(os.environ if env is None else env)
    results = asyncio.run(collect(values, dsn=args.dsn, sqlite=args.sqlite, skip_db=args.skip_db))
    print(render_json(results) if args.json else render_text(results))
    blockers, _, _ = summarize(results)
    return 1 if blockers else 0


if __name__ == "__main__":  # pragma: no cover - ручной запуск
    sys.exit(main())
