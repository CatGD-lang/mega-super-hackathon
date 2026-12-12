"""Контекст запроса: единственный владелец request-id (contextvar + функции ASGI).

Модуль намеренно не зависит от фреймворка: ни Starlette, ни FastAPI здесь не
импортируются. Всё, что связано с request-id, живёт только тут:

* ``request_id_var`` — ``ContextVar`` со значением текущего запроса;
* ``current_request_id`` / ``new_request_id`` / ``set_request_id`` /
  ``reset_request_id`` — get/set/reset и генерация;
* ``bind_request_id`` — тонкая ASGI-обёртка (контекст + ``scope["state"]``);
* ``RequestIdMiddleware`` — готовая middleware: тот же id в контексте, в
  ``request.state.request_id`` и в заголовке ответа ``X-Request-ID``.

``web/middleware/request_id.py`` — публичный реэкспорт этих имён для
совместимости импортов (тесты, ``web/app.py``); своего контекста там нет.
``web/runtime.py`` оборачивает ``bind_request_id`` тем же способом, поэтому
логи, обработчики и заголовок ответа всегда видят одно и то же значение.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from typing import Any

# Текущий request-id обрабатываемого запроса (``None`` вне запроса).
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Имя заголовка (в нижнем регистре — как в ASGI) и ключ в ``scope["state"]``.
REQUEST_ID_HEADER = "x-request-id"
REQUEST_ID_STATE_KEY = "request_id"

Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def current_request_id() -> str | None:
    """Вернуть request-id текущего контекста (или ``None``)."""
    return request_id_var.get()


def new_request_id() -> str:
    """Сгенерировать новый request-id."""
    return uuid.uuid4().hex


def set_request_id(value: str) -> Token[str | None]:
    """Положить ``value`` в контекст, вернув токен для ``reset_request_id``."""
    return request_id_var.set(value)


def reset_request_id(token: Token[str | None]) -> None:
    """Восстановить прежнее значение контекста по токену ``set_request_id``."""
    request_id_var.reset(token)


def _header_request_id(scope: Scope) -> str | None:
    """Достать входной ``x-request-id`` из заголовков ASGI-scope."""
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.decode("latin-1").lower() == REQUEST_ID_HEADER:
            value = raw_value.decode("latin-1").strip()
            if value:
                return value
    return None


def resolve_request_id(scope: Scope) -> str:
    """Входной ``x-request-id`` или новый сгенерированный id."""
    return _header_request_id(scope) or new_request_id()


def bind_request_id(app: ASGIApp) -> ASGIApp:
    """Обернуть ASGI-приложение, привязав request-id на время запроса.

    Использует входящий ``x-request-id``, иначе генерирует новый. Значение
    кладётся в ``ContextVar`` и в ``scope["state"]["request_id"]``; в ``finally``
    контекст восстанавливается, поэтому вложенные/соседние запросы не «залипают».
    """

    async def wrapper(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return
        request_id = resolve_request_id(scope)
        scope.setdefault("state", {})[REQUEST_ID_STATE_KEY] = request_id
        token = set_request_id(request_id)
        try:
            await app(scope, receive, send)
        finally:
            reset_request_id(token)

    return wrapper


def _with_request_id_header(headers: list[tuple[bytes, bytes]], request_id: str) -> list[Any]:
    """Копия заголовков ответа с ``x-request-id`` = ``request_id`` (без дублей)."""
    name = REQUEST_ID_HEADER.encode("latin-1")
    kept = [
        (key, value) for key, value in headers if key.decode("latin-1").lower() != REQUEST_ID_HEADER
    ]
    kept.append((name, request_id.encode("latin-1")))
    return kept


class _ResponseHeaderInjector:
    """ASGI-обёртка: проставляет ``X-Request-ID`` в начало ответа."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = _with_request_id_header(
                    list(message.get("headers") or []), current_request_id() or ""
                )
            await send(message)

        await self.app(scope, receive, send_with_header)


class RequestIdMiddleware:
    """Middleware request-id: контекст + state + заголовок ответа ``X-Request-ID``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = bind_request_id(_ResponseHeaderInjector(app))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


__all__ = [
    "ASGIApp",
    "REQUEST_ID_HEADER",
    "REQUEST_ID_STATE_KEY",
    "RequestIdMiddleware",
    "bind_request_id",
    "current_request_id",
    "new_request_id",
    "request_id_var",
    "reset_request_id",
    "resolve_request_id",
    "set_request_id",
]
