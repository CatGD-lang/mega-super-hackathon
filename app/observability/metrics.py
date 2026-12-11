"""Prometheus-метрики HTTP/Telegram/AI/БД и ASGI-middleware для их сбора.

Свой ``CollectorRegistry`` — глобальный ``REGISTRY`` не трогаем, чтобы не
конфликтовать с метриками чужих модулей. ``install(app)`` вешает middleware,
``metrics_router()`` отдаёт ``GET /metrics`` в формате Prometheus 0.0.4.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Response
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

REGISTRY = CollectorRegistry()

DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.0)

http_requests_total = Counter(
    "http_requests_total",
    "Всего HTTP-запросов",
    ["method", "route", "status"],
    registry=REGISTRY,
)
http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "Длительность HTTP-запросов, секунды",
    ["method", "route"],
    buckets=DURATION_BUCKETS,
    registry=REGISTRY,
)
telegram_updates_total = Counter(
    "telegram_updates_total",
    "Всего Telegram-обновлений",
    ["result"],
    registry=REGISTRY,
)
queue_depth = Gauge(
    "queue_depth",
    "Текущая длина очереди",
    ["queue"],
    registry=REGISTRY,
)
ai_calls_total = Counter(
    "ai_calls_total",
    "Вызовы AI-модели",
    ["model", "outcome"],
    registry=REGISTRY,
)
ai_degraded_total = Counter(
    "ai_degraded_total",
    "Деградации AI (fallback/regex)",
    ["reason"],
    registry=REGISTRY,
)
db_pool_in_use = Gauge(
    "db_pool_in_use",
    "Занятые соединения пула БД",
    ["backend"],
    registry=REGISTRY,
)


def record_http_request(method: str, route: str, status: int, duration_s: float) -> None:
    """Учесть один HTTP-запрос в счётчике и гистограмме."""
    http_requests_total.labels(method=method, route=route, status=str(status)).inc()
    http_request_duration_seconds.labels(method=method, route=route).observe(duration_s)


def track_telegram_update(result: str) -> None:
    telegram_updates_total.labels(result=result).inc()


def set_queue_depth(queue: str, depth: float) -> None:
    queue_depth.labels(queue=queue).set(depth)


def track_ai_call(model: str, outcome: str) -> None:
    ai_calls_total.labels(model=model, outcome=outcome).inc()


def track_ai_degraded(reason: str) -> None:
    ai_degraded_total.labels(reason=reason).inc()


def set_db_pool_in_use(backend: str, value: float) -> None:
    db_pool_in_use.labels(backend=backend).set(value)


def render_metrics() -> bytes:
    """Сериализовать реестр в текстовый формат Prometheus."""
    return generate_latest(REGISTRY)


class MetricsMiddleware:
    """Чистый ASGI-middleware: нормализует route, меряет latency, инкрементит."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "")
        started = time.perf_counter()
        status_holder = {"status": 500}

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration_s = time.perf_counter() - started
            route_obj = scope.get("route")
            route = getattr(route_obj, "path", None) or "unmatched"
            record_http_request(method, route, status_holder["status"], duration_s)


def install(app: Any) -> None:
    """Подключить middleware сбора метрик к приложению."""
    app.add_middleware(MetricsMiddleware)


def metrics_router() -> APIRouter:
    """Роутер с ``GET /metrics`` (text/plain; version=0.0.4)."""
    router = APIRouter()

    @router.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(
            content=render_metrics(),
            headers={"Content-Type": "text/plain; version=0.0.4; charset=utf-8"},
        )

    return router


__all__ = [
    "REGISTRY",
    "MetricsMiddleware",
    "ai_calls_total",
    "ai_degraded_total",
    "db_pool_in_use",
    "http_request_duration_seconds",
    "http_requests_total",
    "install",
    "metrics_router",
    "queue_depth",
    "record_http_request",
    "render_metrics",
    "set_db_pool_in_use",
    "set_queue_depth",
    "telegram_updates_total",
    "track_ai_call",
    "track_ai_degraded",
    "track_telegram_update",
]
