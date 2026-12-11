"""Middleware request-id: ``X-Request-ID`` или сгенерированный ``uuid4().hex``.

Идентификатор кладётся в ``scope["state"]["request_id"]`` (доступен как
``request.state.request_id``) и в contextvar этого модуля. Свой contextvar,
а не из ``app/observability`` (это отдельная задача): модуль самодостаточен.

Дополнительно тот же id возвращается в заголовке ответа ``X-Request-ID``,
поэтому клиент видит эхо присланного значения или сгенерированное.
"""

from __future__ import annotations

from contextvars import ContextVar
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["RequestIdMiddleware", "current_request_id"]

_REQUEST_ID: ContextVar[str | None] = ContextVar("shield_request_id", default=None)


def current_request_id() -> str | None:
    """Текущий request-id для обработчика/лога; вне запроса — ``None``."""
    return _REQUEST_ID.get()


class RequestIdMiddleware:
    """Проставлять request-id в state, contextvar и заголовок ответа."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id")
        request_id = incoming or uuid4().hex

        state = scope.setdefault("state", {})
        state["request_id"] = request_id

        token = _REQUEST_ID.set(request_id)

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            _REQUEST_ID.reset(token)
