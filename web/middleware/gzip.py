"""Хелперы для GZip-сжатия ответов (обёртка над Starlette GZipMiddleware).

Обычно вызывается из :func:`web.middleware.install`; отдельный модуль нужен,
чтобы порядок middleware был явным: gzip должен стоять *снаружи* ETag
(тогда ETag считается по несжатому телу), но *внутри* request-id.
"""

from __future__ import annotations

from typing import Any

from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp

__all__ = ["DEFAULT_MINIMUM_SIZE", "GZipMiddleware", "has_gzip", "install_gzip"]

DEFAULT_MINIMUM_SIZE = 500


def has_gzip(app: Any) -> bool:
    """Уже включён ли ``GZipMiddleware`` в стек приложения."""
    return any(
        getattr(middleware, "cls", None) is GZipMiddleware
        for middleware in getattr(app, "user_middleware", [])
    )


def install_gzip(app: ASGIApp, *, minimum_size: int = DEFAULT_MINIMUM_SIZE) -> bool:
    """Включить gzip, если его ещё нет. True — добавили, False — уже был."""
    if has_gzip(app):
        return False
    app.add_middleware(GZipMiddleware, minimum_size=minimum_size)
    return True
