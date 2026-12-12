"""CLI обслуживания месячных партиций ``events`` и ретеншена.

Запуск из корня репозитория (DSN берётся из ``--dsn`` или ``SHIELD_PG_DSN``)::

    python scripts/maintain_partitions.py --dry-run
    python scripts/maintain_partitions.py --months-ahead 4 --keep-months 12
    python scripts/maintain_partitions.py --purge

Скрипт печатает JSON-отчёт::

    {"skipped": false, "created": [...], "dropped": [...], "purged": {...}}

Код возврата: 0 — успех (в том числе ``skipped`` из-за занятого advisory-lock),
1 — ошибка или не задан DSN.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# Чтобы ``app.db.pg`` импортировался и при запуске файлом (без editable install).
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.db.pg.partitions import (  # noqa: E402 - путь поправлен выше
    DEFAULT_KEEP_MONTHS,
    DEFAULT_MONTHS_AHEAD,
    DEFAULT_MONTHS_BACK,
    run_maintenance,
)
from app.db.pg.pool import ENV_DSN, open_pool  # noqa: E402

DEFAULT_DSN_ENV = ENV_DSN
#: DDL обслуживания на медленном диске идёт минутами: жёсткие 30 с не годятся.
CLI_COMMAND_TIMEOUT = 300.0


def build_parser() -> argparse.ArgumentParser:
    """Собрать парсер аргументов командной строки."""
    parser = argparse.ArgumentParser(
        prog="maintain_partitions.py",
        description="Обслуживание месячных партиций events и ретеншен служебных строк.",
    )
    parser.add_argument("--dsn", default=None, help=f"DSN PostgreSQL (иначе ${DEFAULT_DSN_ENV})")
    parser.add_argument(
        "--months-back",
        type=int,
        default=DEFAULT_MONTHS_BACK,
        help="сколько пропущенных месяцев назад добить (по умолчанию 1)",
    )
    parser.add_argument(
        "--months-ahead",
        type=int,
        default=DEFAULT_MONTHS_AHEAD,
        help="сколько месяцев вперёд держать партиции (по умолчанию 3)",
    )
    parser.add_argument(
        "--keep-months",
        type=int,
        default=DEFAULT_KEEP_MONTHS,
        help="сколько месяцев хранить events перед удалением партиций (по умолчанию 12)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="ничего не удалять: только показать кандидатов на удаление",
    )
    parser.add_argument(
        "--purge",
        action="store_true",
        help="удалить просроченные update_dedup / action_outbox / portal_sessions",
    )
    return parser


def _resolve_dsn(args: argparse.Namespace, env: dict[str, str] | None = None) -> str:
    """DSN из ``--dsn`` или окружения; ``ValueError``, если пусто."""
    source = os.environ if env is None else env
    dsn = (args.dsn or source.get(DEFAULT_DSN_ENV) or "").strip()
    if not dsn:
        raise ValueError(f"DSN не задан: укажите --dsn или {DEFAULT_DSN_ENV}")
    return dsn


async def amain(argv: Sequence[str] | None = None) -> int:
    """Асинхронная точка входа: разобрать аргументы, обслужить, напечатать JSON."""
    args = build_parser().parse_args(argv)
    try:
        dsn = _resolve_dsn(args)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    pool = await open_pool(dsn, command_timeout=CLI_COMMAND_TIMEOUT)
    try:
        report: dict[str, Any] = await run_maintenance(
            pool,
            months_back=args.months_back,
            months_ahead=args.months_ahead,
            keep_months=args.keep_months,
            dry_run=args.dry_run,
            purge=args.purge,
        )
    finally:
        await pool.close()
    print(json.dumps(report, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Синхронная обёртка: ``asyncio.run`` плюс обработка ошибок в код 1."""
    try:
        return asyncio.run(amain(argv))
    except Exception as exc:  # noqa: BLE001 - CLI обязан вернуть код, а не traceback
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
