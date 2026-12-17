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
from hmac import compare_digest
from typing import Any

from fastapi import Depends, HTTPException, Request

from app.observability import (
    bind_request_id,
    metrics_router,
    ready_router,
)
from app.observability import (
    install as install_metrics,
)
from app.observability.context import current_request_id
from app.services.feed_delivery import WEBHOOK_PATH
from web.security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SecurityHeadersMiddleware,
    csrf_issue,
    csrf_verify,
    origin_allowed,
)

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


UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _header_map(scope: Scope) -> dict[str, str]:
    """Заголовки ASGI-запроса словарём в нижнем регистре."""
    return {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in (scope.get("headers") or [])
    }


async def _deny(send: Send, status: int, detail: str) -> None:
    """Ответить JSON-ошибкой, не пропуская запрос в приложение."""
    import json

    body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class CrossOriginGuard:
    """Защита небезопасных методов: ``Origin``-проверка и double-submit CSRF.

    ``Origin`` проверяется **только если он есть** в запросе: браузер присылает
    его всегда для POST/PUT/PATCH/DELETE, а не-браузерные клиенты (curl, тесты,
    сервис-сервис) — нет, и для них остаются CSRF-токен и аутентификация.
    Так классический cross-site form POST блокируется, а демо и тесты не ломаются.

    ``csrf=True`` дополнительно требует пару «cookie ``portal_csrf`` + заголовок
    ``X-CSRF-Token``», а на GET выдаёт cookie, если её нет (double-submit).
    """

    UNSAFE = UNSAFE_METHODS

    def __init__(
        self,
        app: Any,
        *,
        csrf: bool = False,
        allowed: set[str] | None = None,
        csrf_paths: set[str] | frozenset[str] | None = None,
        require_origin: bool = False,
    ) -> None:
        self.app = app
        self.csrf = csrf
        self.require_origin = require_origin
        self.allowed = allowed
        # Пути, на которых CSRF-cookie выдаётся даже при выключенном общем
        # toggle: иначе форма, требующая CSRF всегда, не получит токен.
        self.csrf_paths = frozenset(csrf_paths or ())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = _header_map(scope)
        if scope.get("method") in self.UNSAFE:
            origin = headers.get("origin")
            internal_feed = scope.get("path") == WEBHOOK_PATH
            if self.require_origin and not internal_feed and not origin:
                await _deny(send, 403, "недопустимый Origin")
                return
            if origin is not None and not origin_allowed(
                origin, headers.get("host"), allowed=self.allowed
            ):
                logger.warning("отклонён cross-origin запрос: %s", origin)
                await _deny(send, 403, "недопустимый Origin")
                return
            # The internal feed webhook has its own mandatory service credential.
            if self.csrf and not internal_feed and not self._csrf_ok(headers):
                logger.warning("отклонён запрос без CSRF-пары: %s", scope.get("path"))
                await _deny(send, 403, "нужен CSRF-токен")
                return
            await self.app(scope, receive, send)
            return
        if not self.csrf and scope.get("path") not in self.csrf_paths:
            await self.app(scope, receive, send)
            return
        # GET/HEAD: выдаём CSRF-cookie, если её нет (JS прочитает и запомнит).
        if CSRF_COOKIE in self._cookies(headers):
            await self.app(scope, receive, send)
            return

        token, _ = csrf_issue()

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers_out = message.setdefault("headers", [])
                secure = "; Secure" if self.require_origin else ""
                cookie = (f"{CSRF_COOKIE}={token}; Path=/; SameSite=Lax; Max-Age=43200"
                          f"{secure}").encode("latin-1")
                headers_out.append((b"set-cookie", cookie))
            await send(message)

        await self.app(scope, receive, send_wrapper)

    @staticmethod
    def _cookies(headers: dict[str, str]) -> dict[str, str]:
        """Разобрать заголовок ``Cookie`` в словарь."""
        from http.cookies import SimpleCookie

        raw = headers.get("cookie")
        if not raw:
            return {}
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:  # noqa: BLE001 - битая cookie не должна ронять запрос
            return {}
        return {key: morsel.value for key, morsel in jar.items()}

    def _csrf_ok(self, headers: dict[str, str]) -> bool:
        """Сошлись ли cookie и заголовок CSRF (double-submit)."""
        return csrf_verify(
            self._cookies(headers).get(CSRF_COOKIE),
            headers.get(CSRF_HEADER.lower()),
        )


def install(
    app: Any,
    *,
    secure: bool = False,
    probe: Callable[[], Any] | None = None,
    with_ready: bool = True,
    with_metrics: bool = True,
    csrf: bool = False,
    allowed_origins: set[str] | None = None,
    csrf_paths: set[str] | frozenset[str] | None = None,
    require_origin: bool = False,
    metrics_token: str = "",
    private_api: bool = False,
) -> None:
    """Подключить инфраструктурные middleware и служебные роуты.

    ``probe`` — функция без аргументов, возвращающая ``StoreBundle`` (или
    ``LegacyProbe``) на момент запроса: бандл открывается в ``lifespan``, поэтому
    на этапе сборки приложения его ещё нет. ``csrf`` включает строгую
    double-submit проверку небезопасных методов (по умолчанию только ``Origin``).
    """
    app.add_middleware(SecurityHeadersMiddleware, secure=secure, private_api=private_api)
    if with_metrics:
        install_metrics(app)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(
        CrossOriginGuard,
        csrf=csrf,
        allowed=allowed_origins,
        csrf_paths=csrf_paths,
        require_origin=require_origin,
    )
    if with_metrics:
        router = metrics_router()
        if metrics_token:
            expected = b"Bearer " + metrics_token.encode()

            async def require_metrics_token(request: Request) -> None:
                actual = request.headers.get("authorization", "").encode("latin-1")
                if not compare_digest(actual, expected):
                    raise HTTPException(401, "нужен доступ к метрикам", headers={
                        "WWW-Authenticate": "Bearer", "Cache-Control": "no-store",
                    })

            app.include_router(router, dependencies=[Depends(require_metrics_token)])
        else:
            app.include_router(router)
    if with_ready:
        app.include_router(ready_router(probe or (lambda: None)))


__all__ = [
    "REQUEST_ID_HEADER",
    "CrossOriginGuard",
    "LegacyProbe",
    "RequestIdMiddleware",
    "install",
]
