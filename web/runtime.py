"""Рантайм веб-приложения: request-id, security-заголовки, метрики, ``/api/ready``.

Собирает в одном месте всё, что должно быть подключено к FastAPI **до** бизнес-роутов,
чтобы ``web/app.py`` оставался про домен, а не про инфраструктуру:

* ``RequestIdMiddleware`` — тянет ``x-request-id`` из запроса (или генерирует),
  кладёт в ``ContextVar`` логов и возвращает в заголовке ответа;
* ``SecurityHeadersMiddleware`` (``web/security.py``) — nosniff/deny/политики, HSTS только при TLS;
* ``MetricsMiddleware`` + ``GET /metrics`` (``app/observability/metrics.py``);
* ``GET /api/ready`` (``app/observability/ready.py``) — проверка БД/кэша, 200/503.

Порядок middleware важен: request-id снаружи (нужен при логировании ответа), затем
метрики, затем security-заголовки. ``add_middleware`` в Starlette вставляет в начало
списка, поэтому добавляем в обратном порядке.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.observability import (
    bind_request_id,
    metrics_router,
    ready_router,
)
from app.observability import (
    install as install_metrics,
)
from app.observability.context import current_request_id
from web.security import SecurityHeadersMiddleware

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "x-request-id"

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


class _HeaderInjector:
    """ASGI-обёртка: добавляет ``X-Request-ID`` в начало ответа."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                request_id = current_request_id()
                if request_id:
                    headers = message.setdefault("headers", [])
                    headers.append(
                        (REQUEST_ID_HEADER.encode("latin-1"), request_id.encode("latin-1"))
                    )
            await send(message)

        await self.app(scope, receive, send_wrapper)


class RequestIdMiddleware:
    """Middleware request-id: генерация/приём + прокидывание в заголовок ответа."""

    def __init__(self, app: Any) -> None:
        self.app = bind_request_id(_HeaderInjector(app))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


class LegacyProbe:
    """Готовностный «бандл» для SQLite-демо, когда ``StoreBundle`` не создаётся.

    ``build_ready`` ждёт объект с ``backend`` и ``ping()`` — этого достаточно,
    чтобы ``/api/ready`` честно отвечал без открытия второго соединения к базе.
    """

    backend = "sqlite"

    def __init__(self, path: Any, *, check: Callable[[], Awaitable[bool]] | None = None) -> None:
        self.path = path
        self._check = check

    async def ping(self) -> bool:
        """``True``, если файл базы на месте и читается."""
        if self._check is not None:
            return bool(await self._check())
        return bool(getattr(self.path, "exists", lambda: False)())


def install(
    app: Any,
    *,
    secure: bool = False,
    probe: Callable[[], Any] | None = None,
    with_ready: bool = True,
    with_metrics: bool = True,
) -> None:
    """Подключить инфраструктурные middleware и служебные роуты.

    ``probe`` — функция без аргументов, возвращающая ``StoreBundle`` (или
    ``LegacyProbe``) на момент запроса: бандл открывается в ``lifespan``, поэтому
    на этапе сборки приложения его ещё нет.
    """
    app.add_middleware(SecurityHeadersMiddleware, secure=secure)
    if with_metrics:
        install_metrics(app)
    app.add_middleware(RequestIdMiddleware)
    if with_metrics:
        app.include_router(metrics_router())
    if with_ready:
        app.include_router(ready_router(probe or (lambda: None)))


__all__ = [
    "REQUEST_ID_HEADER",
    "LegacyProbe",
    "RequestIdMiddleware",
    "install",
]
