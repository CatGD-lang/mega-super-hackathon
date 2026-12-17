"""ASGI-сервис приёма Telegram-webhook (ingress).

Отдельное приложение, не смешанное с сайтом дашборда: сюда приходят только
апдейты от Telegram, и от скорости ответа зависит, будет ли Telegram повторять
доставку. Поэтому webhook-эндпоинт ничего не обрабатывает сам — он проверяет
секрет, разбирает конверт, отсекает дубли и кладёт апдейт в очередь шарда
(``app.transport.webhook.WebhookReceiver``), а тяжёлую работу делают воркеры
шарда в фоне.

Коды ответов:

* ``accepted`` → ``200 {"status": "accepted", "shard": N}`` — принято в очередь;
* ``duplicate`` → ``200 {"status": "duplicate"}`` — уже видели, повтор не страшен;
* ``unauthorized`` → ``401`` — секрет не сошёлся;
* ``invalid`` → ``400`` — битый JSON/не объект/нет ``update_id``;
* ``rejected`` → ``503`` — очередь шарда переполнена, Telegram повторит;
* тело больше лимита → ``413`` (по ``Content-Length``, без чтения тела);
* ``bot_id`` не положительное целое → ``404``.

Слой намеренно не зависит от aiogram ``Dispatcher``: только FastAPI, транспорт
и наблюдаемость.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.observability.ready import build_ready
from app.transport.webhook import (
    ACCEPTED,
    DUPLICATE,
    INVALID,
    REJECTED,
    UNAUTHORIZED,
    HandleResult,
)
from web.security import SecurityHeadersMiddleware

logger = logging.getLogger("app.transport.api")

# Имя заголовка с секретом — ровно как у Telegram Bot API.
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"

# Статус обработки -> HTTP-код ответа Telegram.
STATUS_TO_HTTP: dict[str, int] = {
    ACCEPTED: 200,
    DUPLICATE: 200,
    UNAUTHORIZED: 401,
    INVALID: 400,
    REJECTED: 503,
}

# Значение по умолчанию: 1 МБ хватает любому реальному апдейту с запасом.
DEFAULT_MAX_BODY_BYTES = 1_000_000

# Путь webhook по умолчанию: ``POST /tg/{bot_id}/webhook``.
DEFAULT_PATH_PREFIX = "/tg"


class Receiver(Protocol):
    """Что нужно сервису от приёмника апдейтов (duck-typing под ``WebhookReceiver``).

    Достаточно одного метода: так в тестах и в мультиботовом ingress
    (``scripts/run_webhook.py``) можно подставить любую реализацию.
    """

    async def handle(
        self,
        bot_id: int,
        payload: dict[str, Any],
        secret_header: str | None,
    ) -> HandleResult:
        """Обработать апдейт и вернуть результат маршрутизации."""
        ...


def _content_length(request: Request) -> int | None:
    """Размер тела из ``Content-Length``; ``None`` — заголовка нет или он битый."""
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _extract_update_id(payload: Any) -> int | None:
    """``update_id`` из апдейта для лога; ``None``, если его нет/он не целый."""
    if not isinstance(payload, dict):
        return None
    value = payload.get("update_id")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _parse_bot_id(raw: str) -> int | None:
    """Разобрать ``bot_id`` из пути: только положительное целое, иначе ``None``."""
    try:
        bot_id = int(raw)
    except (TypeError, ValueError):
        return None
    return bot_id if bot_id > 0 else None


def _error(status: str, detail: str) -> dict[str, Any]:
    """Короткое тело ошибки: только статус и причина, без содержимого апдейта."""
    return {"status": status, "detail": detail}


def create_transport_app(
    receiver: Receiver,
    *,
    ready_getter: Callable[[], Any] | None = None,
    secure: bool = False,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    path_prefix: str = DEFAULT_PATH_PREFIX,
    lifespan: Callable[[FastAPI], Any] | None = None,
) -> FastAPI:
    """Собрать ASGI-приложение приёма webhook.

    ``ready_getter`` возвращает bundle для ``/readyz`` (sync или async); без него
    ``/readyz`` отвечает ``ok`` по факту живости процесса. ``secure`` включает
    HSTS в security-заголовках (только за HTTPS). ``max_body_bytes`` — предел
    размера тела; ``path_prefix`` — префикс webhook-пути. ``lifespan`` —
    необязательный ASGI-lifespan (в нём ``scripts/run_webhook.py`` поднимает
    воркеры шардов).
    """
    if max_body_bytes < 1:
        raise ValueError("max_body_bytes должен быть >= 1")

    prefix = path_prefix.rstrip("/")
    webhook_path = f"{prefix}/{{bot_id}}/webhook"

    app = FastAPI(
        title="Phylax Chat Manager · приём Telegram-webhook",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(SecurityHeadersMiddleware, secure=secure)
    app.state.receiver = receiver
    app.state.ready_getter = ready_getter
    app.state.max_body_bytes = max_body_bytes

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        """Liveness: процесс жив и отвечает, зависимостей не трогаем."""
        return JSONResponse({"status": "ok"})

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        """Readiness: готовность через ``build_ready``; никогда не бросает."""
        if ready_getter is None:
            # Проверять нечего: сервис без БД, живости достаточно.
            return JSONResponse({"status": "ok", "backend": "none", "checks": {}})
        try:
            bundle = ready_getter()
            if hasattr(bundle, "__await__"):
                bundle = await bundle
            payload, status = await build_ready(bundle)
        except Exception as exc:  # noqa: BLE001 - готовность обязана ответить JSON
            payload = {
                "status": "degraded",
                "backend": "unknown",
                "checks": {"internal": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}},
            }
            status = 503
        return JSONResponse(payload, status_code=status)

    @app.post(webhook_path, include_in_schema=False)
    async def webhook(bot_id: str, request: Request) -> JSONResponse:
        """Принять апдейт Telegram и ответить максимально быстро."""
        started = time.perf_counter()

        parsed_bot_id = _parse_bot_id(bot_id)
        if parsed_bot_id is None:
            logger.info("webhook: некорректный bot_id=%r", bot_id)
            return JSONResponse(_error(INVALID, "некорректный bot_id"), status_code=404)

        # Размер проверяем до чтения тела: мегабайты в память не тянем.
        declared = _content_length(request)
        if declared is not None and declared > max_body_bytes:
            logger.warning(
                "webhook: тело больше лимита",
                extra={"status": INVALID, "reason": "слишком большое тело"},
            )
            return JSONResponse(
                _error("too_large", f"тело больше {max_body_bytes} байт"),
                status_code=413,
            )

        # Читаем потоково и рвём соединение, как только превысили лимит: даже
        # chunked-тело без Content-Length не раздувает память процесса.
        chunks: list[bytes] = []
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > max_body_bytes:
                logger.warning(
                    "webhook: тело больше лимита",
                    extra={"status": INVALID, "reason": "слишком большое тело"},
                )
                return JSONResponse(
                    _error("too_large", f"тело больше {max_body_bytes} байт"),
                    status_code=413,
                )
            chunks.append(chunk)
        body = b"".join(chunks)

        try:
            payload = json.loads(body or b"null")
        except (ValueError, UnicodeDecodeError) as exc:
            logger.info(
                "webhook: битый JSON (%s)",
                type(exc).__name__,
                extra={"status": INVALID, "reason": "битый JSON"},
            )
            return JSONResponse(_error(INVALID, "невалидный JSON"), status_code=400)

        if not isinstance(payload, dict):
            logger.info(
                "webhook: тело не объект (%s)",
                type(payload).__name__,
                extra={"status": INVALID, "reason": "тело не объект"},
            )
            return JSONResponse(_error(INVALID, "апдейт должен быть объектом"), status_code=400)

        update_id = _extract_update_id(payload)
        result = await receiver.handle(parsed_bot_id, payload, request.headers.get(SECRET_HEADER))

        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        # Одна строка на апдейт: ни текста сообщения, ни секрета — только мета.
        logger.info(
            "webhook bot_id=%s update_id=%s status=%s shard=%s duration_ms=%s",
            parsed_bot_id,
            update_id,
            result.status,
            result.shard,
            duration_ms,
            extra={
                "update_id": update_id,
                "status": result.status,
                "duration_ms": duration_ms,
            },
        )

        status_code = STATUS_TO_HTTP.get(result.status, 500)
        body_out: dict[str, Any]
        if result.status == ACCEPTED:
            body_out = {"status": ACCEPTED, "shard": result.shard}
        elif result.status == DUPLICATE:
            # Контракт Telegram-ретрансмиссии: ровно ``{"status": "duplicate"}``.
            body_out = {"status": DUPLICATE}
        elif result.status == REJECTED:
            # Telegram увидит 503 и придёт снова — это и нужно при перегрузке.
            body_out = _error(REJECTED, "перегрузка, повторите позже")
            body_out["shard"] = result.shard
        else:
            body_out = _error(result.status, "апдейт не принят")
        return JSONResponse(body_out, status_code=status_code)

    return app


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_PATH_PREFIX",
    "SECRET_HEADER",
    "STATUS_TO_HTTP",
    "Receiver",
    "create_transport_app",
]
