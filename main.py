"""Точка входа: проверка конфигурации или запуск Telegram и/или VK.

Запуск выполняет пользователь вручную:
    python main.py --check   # проверка конфига и БД без сети
    python main.py           # polling настроенных платформ
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Sequence
from dataclasses import replace
from pathlib import Path

from app import __version__
from app.bot import App, build_app, validate_bot_backend
from app.commands import publish_bot_commands
from app.db.database import PROJECT_ROOT, connect, init_db
from app.db.repositories import Repositories
from app.utils.logging import setup_logging
from app.utils.rights import check_startup_rights, run_startup_rights_check
from app.utils.settings import (
    ConfigError, database_path_setting, load_local_config, load_settings, local_value,
)
from app.vk.config import VKConfig, load_vk_config, local_vk_values
from app.vk.runner import RuntimePolicy, run_vk

logger = logging.getLogger(__name__)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Бот модерации Telegram и VK")
    parser.add_argument(
        "--check",
        action="store_true",
        help="проверить конфиг и БД без подключения к Telegram и VK",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser.parse_args(argv)


async def _run_telegram(app: App, stop: asyncio.Event) -> int:
    async def stop_polling() -> None:
        await stop.wait()
        await app.dispatcher.stop_polling()

    logger.info("Telegram: разрешённых чатов: %d", len(app.settings.allowed_chat_ids))
    try:
        if stop.is_set():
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
        await run_startup_rights_check(app.bot, app.settings.allowed_chat_ids)
        try:
            await publish_bot_commands(app.bot)
        except Exception:
            # Меню команд — удобство: без него бот модерирует как обычно.
            logger.exception("не удалось обновить меню команд, продолжаю запуск")
        if stop.is_set():
            return 0
        logger.info("Telegram: polling, updates: %s", ", ".join(allowed_updates))
        # Снятие истёкших /ro и /lockdown без действий админа.
        app.start_maintenance()
        stopper = asyncio.create_task(stop_polling())
        try:
            await app.dispatcher.start_polling(
                app.bot, allowed_updates=allowed_updates, handle_signals=False, close_bot_session=False,
            )
        finally:
            stopper.cancel()
            await asyncio.gather(stopper, return_exceptions=True)
        return 0
    finally:
        await app.close()
        logger.info("Telegram: остановлен")


async def _run_platform(name: str, job: Awaitable[int]) -> int:
    try:
        return await job
    except Exception as exc:
        # Сырые исключения провайдера могут содержать учётные данные.
        logger.error("%s: остановлен из-за ошибки (%s)", name, type(exc).__name__)
        return 1


async def _migrate(path: Path) -> None:
    conn = await connect(path)
    try:
        await init_db(conn)
    finally:
        await conn.close()


async def run(check: bool) -> int:
    module = load_local_config()
    env = os.environ
    settings = load_settings(module, env) if local_value(module, env, "BOT_TOKEN") else None
    vk_values = local_vk_values(module, env)
    vk = load_vk_config(vk_values)
    if settings is None and not vk.enabled:
        raise ConfigError("не настроен ни один бот: заполните BOT_TOKEN для Telegram "
                          "или SHIELD_VK_TOKEN и SHIELD_VK_GROUP_ID для VK")
    policy = RuntimePolicy.from_env(vk_values) if vk.enabled else None
    validate_bot_backend()
    db_path = (PROJECT_ROOT / database_path_setting(module, env)).resolve()
    if settings is not None:
        settings = replace(settings, database_path=db_path)
    vk = replace(vk, database_path=db_path)

    platforms = " + ".join(name for name, enabled in (("Telegram", settings), ("VK", policy)) if enabled)
    if check:
        await _migrate(db_path)
        print(f"app: {__version__}\nplatforms: {platforms}\ndatabase: {db_path}\nconfig: ok")
        return 0

    if settings is None:
        setup_logging()
    else:
        setup_logging(settings.log_level, settings.log_file)
    logger.info("запуск app %s: %s", __version__, platforms)
    telegram_stop, vk_stop = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def stop_all(*_: object) -> None:
        loop.call_soon_threadsafe(telegram_stop.set)
        loop.call_soon_threadsafe(vk_stop.set)

    installed = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            installed[signum] = signal.signal(signum, stop_all)
        except (OSError, ValueError):
            continue
    try:
        if settings is not None:
            # build_app applies migrations before the VK poller checks the schema.
            app = await build_app(settings)
        else:
            await _migrate(db_path)
            app = None
        jobs: list[Awaitable[int]] = []
        if app is not None:
            jobs.append(_run_platform("Telegram", _run_telegram(app, telegram_stop)))
        if policy is not None and not vk_stop.is_set():
            jobs.append(_run_platform("VK", run_vk(vk, policy, vk_stop)))
        results = await asyncio.gather(*jobs)
        return max(results, default=0)
    finally:
        for signum, previous in installed.items():
            signal.signal(signum, previous)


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
