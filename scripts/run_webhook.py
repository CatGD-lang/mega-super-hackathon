"""CLI-запуск отдельного сервиса приёма Telegram-webhook (ingress).

Сервис держит сотни тысяч пользователей: отвечает Telegram сразу (200 без
ожидания обработки) и честно отдаёт 503 при перегрузке, чтобы Telegram
повторил доставку. Обработка апдейтов идёт в воркерах шардов
(``app.transport.shards.ShardRouter``).

Запуск из корня проекта:

    .venv/Scripts/python.exe scripts/run_webhook.py --host 0.0.0.0 --port 8091 \\
        --bots 123456:secret --shards 4 --queue-size 2000

    # секреты из окружения: SHIELD_WEBHOOK_SECRETS="123:s1,456:s2"
    .venv/Scripts/python.exe scripts/run_webhook.py --dry-run

URL для ``setWebhook``: ``https://<домен>/tg/<bot_id>/webhook`` с
``secret_token``, равным секрету бота.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.observability.logging import configure_logging  # noqa: E402
from app.transport.api import create_transport_app  # noqa: E402
from app.transport.dedup import MemoryDedup  # noqa: E402
from app.transport.shards import ShardRouter  # noqa: E402
from app.transport.webhook import (  # noqa: E402
    UNAUTHORIZED,
    HandleResult,
    UpdateEnvelope,
    WebhookReceiver,
)

# Переменная окружения со списком ``bot_id:secret`` (алиас ``--bots``).
ENV_SECRETS = "SHIELD_WEBHOOK_SECRETS"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8091
DEFAULT_SHARDS = 4
DEFAULT_QUEUE_SIZE = 2000


def parse_bots(raw: str | None) -> dict[int, str | None]:
    """Разобрать список ``bot_id:secret`` через запятую.

    Пустой секрет (``123:``) или его отсутствие (``123``) означает dev-режим:
    проверка секрета отключена (``WebhookReceiver`` пишет warning). Пустая
    строка/``None`` — пустой словарь.
    """
    bots: dict[int, str | None] = {}
    if not raw:
        return bots
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            continue
        bot_part, _, secret_part = item.partition(":")
        try:
            bot_id = int(bot_part.strip())
        except ValueError as exc:
            raise ValueError(f"некорректный bot_id: {bot_part!r}") from exc
        if bot_id <= 0:
            raise ValueError(f"bot_id должен быть > 0: {bot_id}")
        bots[bot_id] = secret_part.strip() or None
    return bots


class MultiBotReceiver:
    """Раздаёт апдейты по ``WebhookReceiver`` конкретного бота.

    У каждого бота свой секрет, поэтому и приёмник свой. Неизвестный ``bot_id``
    получает ``unauthorized``: чужому боту не сообщаем, что его тут не ждут.
    """

    def __init__(self, receivers: dict[int, WebhookReceiver]) -> None:
        self.receivers = receivers

    async def handle(
        self,
        bot_id: int,
        payload: dict[str, Any],
        secret_header: str | None,
    ) -> HandleResult:
        """Найти приёмник бота и обработать апдейт."""
        receiver = self.receivers.get(bot_id)
        if receiver is None:
            return HandleResult(UNAUTHORIZED)
        return await receiver.handle(bot_id, payload, secret_header)


async def handle_update(envelope: UpdateEnvelope) -> None:
    """Обработчик апдейта на шарде (заглушка точки врезки).

    Сюда врезается сборка из ``app/bot.py``: ``Dispatcher``/``Middlewares``
    создаются один раз на процесс, а на каждый апдейт вызывается
    ``await dispatcher.feed_update(bot, Update(...))``. Сам ``app/bot.py`` этот
    скрипт не трогает — точка врезки помечена ниже.
    """
    # TODO(оркестратор): заменить заглушку на реальную обработку, например:
    #   manager = create_manager(...)   # из app/bot.py, один раз на процесс
    #   await manager.dispatch(envelope)
    _ = envelope
    await asyncio.sleep(0)


def build_components(
    bots: dict[int, str | None], *, shards: int, queue_size: int
) -> tuple[ShardRouter, MultiBotReceiver]:
    """Собрать роутер шардов и мультиботовый приёмник."""
    router = ShardRouter(shards, queue_size=queue_size)
    # Дедуп в памяти: один процесс ingress, память не растёт (TTL час).
    receivers = {
        bot_id: WebhookReceiver(router, MemoryDedup(), secret=secret)
        for bot_id, secret in bots.items()
    }
    return router, MultiBotReceiver(receivers)


def build_app(bots: dict[int, str | None], *, shards: int, queue_size: int, secure: bool) -> Any:
    """Собрать ASGI-приложение с поднятием воркеров шардов в lifespan."""
    router, receiver = build_components(bots, shards=shards, queue_size=queue_size)

    @asynccontextmanager
    async def lifespan(_: Any) -> Any:
        """Поднять воркеры шардов на старте и мягко остановить на выходе."""
        await router.start(handle_update)
        try:
            yield
        finally:
            await router.stop()

    return create_transport_app(receiver, secure=secure, lifespan=lifespan)


def _print_routes(app: Any) -> None:
    """Распечатать маршруты приложения (``--dry-run``)."""
    print("маршруты ingress-сервиса:")  # noqa: T201 - CLI-вывод
    for route in app.routes:
        methods = ",".join(sorted(getattr(route, "methods", None) or [])) or "-"
        print(f"  {methods:<6} {getattr(route, 'path', route)}")  # noqa: T201


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI: собрать приложение и (если не ``--dry-run``) запустить uvicorn."""
    parser = argparse.ArgumentParser(
        prog="run_webhook.py",
        description="Отдельный сервис приёма Telegram-webhook",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="адрес прослушивания")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="порт")
    parser.add_argument(
        "--bots",
        default=os.environ.get(ENV_SECRETS),
        help=f"список bot_id:secret через запятую (или env {ENV_SECRETS})",
    )
    parser.add_argument("--shards", type=int, default=DEFAULT_SHARDS, help="число шардов")
    parser.add_argument(
        "--queue-size", type=int, default=DEFAULT_QUEUE_SIZE, help="размер очереди шарда"
    )
    parser.add_argument("--secure", action="store_true", help="включить HSTS (сервис за HTTPS)")
    parser.add_argument(
        "--dry-run", action="store_true", help="только собрать приложение и показать маршруты"
    )
    args = parser.parse_args(argv)

    try:
        bots = parse_bots(args.bots)
    except ValueError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)  # noqa: T201 - CLI-вывод
        return 2
    if not bots:
        print(  # noqa: T201 - CLI-вывод
            f"ошибка: не заданы боты (--bots или env {ENV_SECRETS})",
            file=sys.stderr,
        )
        return 2
    if args.shards < 1 or args.queue_size < 1:
        print("ошибка: --shards и --queue-size должны быть >= 1", file=sys.stderr)  # noqa: T201
        return 2

    configure_logging(level="INFO", json=True)
    app = build_app(bots, shards=args.shards, queue_size=args.queue_size, secure=args.secure)

    if args.dry_run:
        _print_routes(app)
        print(  # noqa: T201 - CLI-вывод
            f"ботов: {len(bots)}, шардов: {args.shards}, очередь: {args.queue_size}"
        )
        return 0

    import uvicorn

    print(  # noqa: T201 - CLI-вывод
        f"ingress слушает http://{args.host}:{args.port} (ботов {len(bots)}, шардов {args.shards})"
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
