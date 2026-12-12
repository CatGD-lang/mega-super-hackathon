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
import logging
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
from app.utils.settings import Settings  # noqa: E402

logger = logging.getLogger(__name__)

# Переменная окружения со списком ``bot_id:secret`` (алиас ``--bots``).
ENV_SECRETS = "SHIELD_WEBHOOK_SECRETS"
# Переменная окружения со списком ``bot_id:token`` (алиас ``--tokens``).
ENV_TOKENS = "SHIELD_BOT_TOKENS"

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


def parse_tokens(raw: str | None) -> dict[int, str]:
    """Разобрать список ``bot_id:token`` через запятую (env ``SHIELD_BOT_TOKENS``).

    Токен Telegram сам имеет вид ``<bot_id>:<секрет>``, поэтому значение берётся
    строкой целиком, а ключом становится числовой префикс до первого двоеточия.
    """
    tokens: dict[int, str] = {}
    if not raw:
        return tokens
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            continue
        bot_part, _, secret = item.partition(":")
        try:
            bot_id = int(bot_part.strip())
        except ValueError as exc:
            raise ValueError(f"некорректный bot_id: {bot_part!r}") from exc
        if bot_id <= 0:
            raise ValueError(f"bot_id должен быть > 0: {bot_id}")
        if not secret.strip():
            raise ValueError(f"пустой токен для бота {bot_id}")
        tokens[bot_id] = item
    return tokens


class AppRegistry:
    """Один ``App`` (``Dispatcher`` + ``Bot`` + БД) на бота, лениво и один раз.

    Сборка приложения дорогая (БД, миграции, восстановление очереди удалений),
    поэтому она делается на первом апдейте конкретного бота, а не на старте
    ingress-сервиса. Настройки берутся из окружения, отличается только токен.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        tokens: dict[int, str] | None = None,
    ) -> None:
        self._settings = settings
        self._tokens = dict(tokens or {})
        self._apps: dict[int, Any] = {}
        self._lock = asyncio.Lock()

    @property
    def tokens(self) -> dict[int, str]:
        """Карта ``bot_id -> токен`` (при отсутствии env — из ``BOT_TOKEN``)."""
        if not self._tokens:
            token = self.resolve_settings().bot_token
            bot_id = int(token.partition(":")[0])
            self._tokens = {bot_id: token}
        return self._tokens

    def resolve_settings(self) -> Settings:
        """Настройки процесса: переданные явно или из окружения (один раз)."""
        if self._settings is None:
            from app.utils.settings import load_settings

            self._settings = load_settings()
        return self._settings

    async def get(self, bot_id: int) -> Any:
        """Приложение бота ``bot_id`` или ``None``, если бот не настроен."""
        app = self._apps.get(bot_id)
        if app is not None:
            return app
        token = self.tokens.get(bot_id)
        if token is None:
            return None
        async with self._lock:
            app = self._apps.get(bot_id)
            if app is not None:
                return app
            from dataclasses import replace

            from app.bot import build_app as build_bot_app

            settings = replace(self.resolve_settings(), bot_token=token)
            app = await build_bot_app(settings)
            app.start_maintenance()
            self._apps[bot_id] = app
            return app

    async def aclose(self) -> None:
        """Закрыть приложения всех ботов (БД, сессии, фоновые задачи)."""
        for bot_id, app in list(self._apps.items()):
            try:
                await app.close()
            except Exception:
                logger.exception("не удалось закрыть приложение бота %s", bot_id)
        self._apps.clear()


def make_handler(registry: AppRegistry) -> Any:
    """Точка врезки: превратить апдейт из очереди шарда в ``feed_update``.

    Ошибка обработки одного апдейта логируется и не рвёт воркер шарда:
    Telegram уже получил 200, повторной доставки не будет.
    """

    async def handle_update(envelope: UpdateEnvelope) -> None:
        from aiogram.types import Update

        app = await registry.get(envelope.bot_id)
        if app is None:
            logger.warning("апдейт для незарегистрированного бота %s", envelope.bot_id)
            return
        try:
            update = Update.model_validate(envelope.payload)
            await app.dispatcher.feed_update(app.bot, update)
        except Exception:
            logger.exception(
                "ошибка обработки апдейта bot=%s update=%s",
                envelope.bot_id,
                envelope.update_id,
            )

    return handle_update


async def handle_update(envelope: UpdateEnvelope) -> None:
    """Заглушка обработчика для тестов и ``--dry-run`` (ничего не делает)."""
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


def build_app(
    bots: dict[int, str | None],
    *,
    shards: int,
    queue_size: int,
    secure: bool,
    tokens: dict[int, str] | None = None,
    registry: AppRegistry | None = None,
) -> Any:
    """Собрать ASGI-приложение с поднятием воркеров шардов в lifespan."""
    router, receiver = build_components(bots, shards=shards, queue_size=queue_size)
    apps = registry if registry is not None else AppRegistry(tokens=tokens)
    handler = make_handler(apps)

    @asynccontextmanager
    async def lifespan(_: Any) -> Any:
        """Поднять воркеры шардов на старте и мягко остановить на выходе."""
        await router.start(handler)
        try:
            yield
        finally:
            await router.stop()
            await apps.aclose()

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
    parser.add_argument(
        "--tokens",
        default=os.environ.get(ENV_TOKENS),
        help=f"список bot_id:token через запятую (или env {ENV_TOKENS}; по умолчанию BOT_TOKEN)",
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
    try:
        tokens = parse_tokens(args.tokens)
    except ValueError as exc:
        print(f"ошибка: {exc}", file=sys.stderr)  # noqa: T201 - CLI-вывод
        return 2

    configure_logging(level="INFO", json=True)
    app = build_app(
        bots,
        shards=args.shards,
        queue_size=args.queue_size,
        secure=args.secure,
        tokens=tokens,
    )

    if args.dry_run:
        _print_routes(app)
        print(  # noqa: T201 - CLI-вывод
            f"ботов: {len(bots)}, шардов: {args.shards}, очередь: {args.queue_size}, "
            f"токенов: {len(tokens) or 'из BOT_TOKEN'}"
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
