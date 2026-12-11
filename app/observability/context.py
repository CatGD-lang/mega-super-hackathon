"""Контекст запроса: request-id в ``ContextVar`` для логов и метрик.

Модуль намеренно не зависит от фреймворка: ``bind_request_id`` оборачивает
любое ASGI-приложение. Это временная реализация — оркестратор сведёт её с
``web/middleware/request_id.py`` из A9 в один общий контекст.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

# Текущий request-id обрабатываемого запроса (``None`` вне запроса).
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

REQUEST_ID_HEADER = "x-request-id"

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def current_request_id() -> str | None:
    """Вернуть request-id текущего контекста (или ``None``)."""
    return request_id_var.get()


def new_request_id() -> str:
    """Сгенерировать новый request-id."""
    return uuid.uuid4().hex


def _header_request_id(scope: Scope) -> str | None:
    """Достать входной ``x-request-id`` из заголовков ASGI-scope."""
    for raw_name, raw_value in scope.get("headers", []):
        if raw_name.decode("latin-1").lower() == REQUEST_ID_HEADER:
            value = raw_value.decode("latin-1").strip()
            if value:
                return value
    return None


def bind_request_id(app: ASGIApp) -> ASGIApp:
    """Обернуть ASGI-приложение, привязав request-id на время запроса.

    Использует входящий ``x-request-id``, иначе генерирует новый. Значение
    кладётся в ``ContextVar`` и в ``scope["state"]["request_id"]``.
    """

    async def wrapper(scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return
        request_id = _header_request_id(scope) or new_request_id()
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)
        try:
            await app(scope, receive, send)
        finally:
            request_id_var.reset(token)

    return wrapper


__all__ = [
    "REQUEST_ID_HEADER",
    "bind_request_id",
    "current_request_id",
    "new_request_id",
    "request_id_var",
]
