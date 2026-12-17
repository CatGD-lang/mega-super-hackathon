"""Запуск отдельного VK Bots Long Poll; без настройки VK или миграции SQLite."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.utils.settings import load_local_config  # noqa: E402
from app.vk.config import ConfigError, load_vk_config, local_vk_values  # noqa: E402
from app.vk.runner import RuntimePolicy, run_vk  # noqa: E402

logger = logging.getLogger(__name__)


async def _main(*, check_only: bool) -> int:
    values = local_vk_values(load_local_config(), os.environ)
    config = load_vk_config(values)
    policy = RuntimePolicy.from_env(values) if config.enabled else RuntimePolicy()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous = signal.getsignal(signum)
        try:
            signal.signal(signum, lambda *_: loop.call_soon_threadsafe(stop.set))
        except (OSError, ValueError):
            continue
        installed[signum] = previous
    try:
        return await run_vk(config, policy, stop, check_only=check_only)
    finally:
        for signum, previous in installed.items():
            signal.signal(signum, previous)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Проверить настройки VK через API и схему БД")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return asyncio.run(_main(check_only=args.check))
    except ConfigError as error:
        logger.error("VK: %s", error)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Never dump raw request bodies, service URLs or a provider exception.
        logger.error("VK: остановлен из-за ошибки; проверьте настройки и состояние SQLite")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
