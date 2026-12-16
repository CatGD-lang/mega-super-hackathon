"""Точка входа: проверка конфигурации или запуск polling.

Запуск выполняет пользователь вручную:
    python main.py --check   # проверка конфига и БД без сети
    python main.py           # polling
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence

from app import __version__
from app.bot import App, build_app
from app.commands import publish_bot_commands
from app.db.repositories import Repositories
from app.utils.logging import setup_logging
from app.utils.rights import check_startup_rights, run_startup_rights_check
from app.utils.settings import ConfigError, Settings, load_settings

logger = logging.getLogger(__name__)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Бот модерации Telegram")
    parser.add_argument(
        "--check",
        action="store_true",
        help="проверить конфиг и БД, не подключаясь к Telegram",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser.parse_args(argv)


def print_check_report(settings: Settings, app: App) -> None:
    print(f"app: {__version__}")
    print(f"database: {settings.database_path.resolve()}")
    print(f"log: {settings.log_file.resolve()}")
    print(f"allowed_chat_ids: {len(settings.allowed_chat_ids)}")
    print(f"routers: {len(app.dispatcher.sub_routers)}")
    print("config: ok")


async def run(check: bool) -> int:
    settings = load_settings()
    setup_logging(settings.log_level, settings.log_file)
    logger.info("запуск app %s", __version__)
    logger.info("разрешённых чатов: %d", len(settings.allowed_chat_ids))

    app = await build_app(settings)
    try:
        if check:
            print_check_report(settings, app)
            return 0

        allowed_updates = app.dispatcher.resolve_used_update_types()
        try:
            problems = await check_startup_rights(
                app.bot,
                Repositories.from_connection(app.conn, platform="telegram"),
            )
            logger.info("проверка прав бота: проблемных чатов %d", len(problems))
        except Exception:
            # Диагностика не должна мешать запуску модерации.
            logger.exception("проверка прав бота не удалась, продолжаю запуск")
        # Сеть используется только здесь, после ветки --check; ошибки не выходят наружу.
        await run_startup_rights_check(app.bot, settings.allowed_chat_ids)
        try:
            await publish_bot_commands(app.bot)
        except Exception:
            # Меню команд — удобство: без него бот модерирует как обычно.
            logger.exception("не удалось обновить меню команд, продолжаю запуск")
        logger.info("polling запущен, updates: %s", ", ".join(allowed_updates))
        # Снятие истёкших /ro и /lockdown без действий админа.
        app.start_maintenance()
        await app.dispatcher.start_polling(app.bot, allowed_updates=allowed_updates)
        return 0
    finally:
        await app.close()
        logger.info("остановлено")


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args.check))
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
