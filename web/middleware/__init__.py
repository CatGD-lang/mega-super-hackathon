"""Пакет middleware веб-API: request-id, GZip и ETag + единая врезка.

Использование в фабрике приложения (``web/app.py`` не меняем — врезка от
оркестратора)::

    from web.middleware import install as install_middleware
    ...
    app = FastAPI(...)
    install_middleware(app)

Порядок выполнения задан явно: **request-id → gzip → etag** (request-id
снаружи, ETag внутри — поэтому ETag считается по несжатому телу).
"""

from __future__ import annotations

from typing import Any

from starlette.middleware.gzip import GZipMiddleware

from web.middleware.etag import ETagMiddleware
from web.middleware.gzip import DEFAULT_MINIMUM_SIZE, has_gzip, install_gzip
from web.middleware.request_id import RequestIdMiddleware, current_request_id

__all__ = [
    "ETagMiddleware",
    "GZipMiddleware",
    "RequestIdMiddleware",
    "current_request_id",
    "install",
    "install_gzip",
    "has_gzip",
]


def _pop_middleware(app: Any, cls: type) -> dict[str, Any] | None:
    """Убрать все экземпляры ``cls`` из стека, вернув kwargs первого."""
    found: dict[str, Any] | None = None
    remaining = []
    for middleware in app.user_middleware:
        if getattr(middleware, "cls", None) is cls:
            if found is None:
                found = dict(getattr(middleware, "kwargs", {}) or {})
            continue
        remaining.append(middleware)
    app.user_middleware[:] = remaining
    return found


def install(app: Any) -> None:
    """Включить request-id, GZip и ETag в правильном порядке (до старта)."""
    # Снимаем возможные старые экземпляры, чтобы порядок был детерминирован.
    gzip_kwargs = _pop_middleware(app, GZipMiddleware)
    _pop_middleware(app, ETagMiddleware)
    _pop_middleware(app, RequestIdMiddleware)

    if gzip_kwargs is None:
        gzip_kwargs = {"minimum_size": DEFAULT_MINIMUM_SIZE}

    # Добавляем от внутреннего к внешнему: last added -> outermost.
    app.add_middleware(ETagMiddleware)
    app.add_middleware(GZipMiddleware, **gzip_kwargs)
    app.add_middleware(RequestIdMiddleware)
