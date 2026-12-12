"""Middleware request-id: публичный реэкспорт единого владельца контекста.

Единственный источник правды — ``app/observability/context.py``: там живут
``request_id_var``, get/set/reset, генерация и сама ``RequestIdMiddleware``.
Этот модуль оставлен ради стабильных импортов (``web/app.py``, тесты,
``web/middleware/__init__.py``) и не заводит собственного ``ContextVar``.

Значение попадает в ``scope["state"]["request_id"]`` (видно как
``request.state.request_id``), в контекст логов и в заголовок ответа
``X-Request-ID`` — это всегда один и тот же id.
"""

from __future__ import annotations

from app.observability.context import (
    REQUEST_ID_HEADER,
    RequestIdMiddleware,
    bind_request_id,
    current_request_id,
    new_request_id,
    request_id_var,
    reset_request_id,
    resolve_request_id,
    set_request_id,
)

__all__ = [
    "REQUEST_ID_HEADER",
    "RequestIdMiddleware",
    "bind_request_id",
    "current_request_id",
    "new_request_id",
    "request_id_var",
    "reset_request_id",
    "resolve_request_id",
    "set_request_id",
]
