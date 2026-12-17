"""Безопасность веб-дашборда: CSRF, cookie сессии, security-заголовки.

Слой для подключения к ``web/app.py`` без его изменения. Здесь только
чистые функции и middleware на Starlette — доменной логики портала нет.

Схема CSRF — double-submit: сервер выдаёт случайный токен в cookie
(``SameSite=Lax``, ``HttpOnly=False``, чтобы JS мог его прочитать) и требует
тот же токен в заголовке ``X-CSRF-Token`` подменяемых форм. Cookie и заголовок
сравниваются в постоянном времени; без обоих значений запрос отклоняется.
"""

from __future__ import annotations

import hmac
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

# Имя cookie сессии — совпадает с ``web.app.SESSION_COOKIE``.
SESSION_COOKIE = "portal_sid"
CSRF_COOKIE = "portal_csrf"
CSRF_HEADER = "X-CSRF-Token"

# Базовые заголовки безопасности, одинаковые для всех ответов.
_BASE_SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}
_HSTS_HEADER = ("Strict-Transport-Security", "max-age=63072000; includeSubDomains")


class PortalAttempts:
    """Bound pre-auth work in the inline worker, without retaining raw codes or IPs."""

    WINDOW = 60
    MAX_KEYS = 32_768

    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._window = -1
        self._counts: dict[bytes, int] = {}

    def allow(self, *checks: tuple[int, str]) -> bool:
        window = int(time.monotonic()) // self.WINDOW
        if window != self._window:
            self._counts.clear()
            self._window = window
        keys = [(limit, hmac.digest(self._key, value.encode(), "sha256"))
                for limit, value in checks]
        if any(self._counts.get(key, 0) >= limit for limit, key in keys):
            return False
        if len(self._counts) + sum(key not in self._counts for _, key in keys) > self.MAX_KEYS:
            return False
        for _, key in keys:
            self._counts[key] = self._counts.get(key, 0) + 1
        return True


# --- CSRF (double-submit) ----------------------------------------------------


def csrf_issue() -> tuple[str, str]:
    """Выдать новый CSRF-токен: ``(значение для cookie, значение хэдера)``.

    Double-submit не требует серверного секрета: оба значения равны, сервер
    лишь проверяет их совпадение. Первое кладём в cookie, второе — в
    ``X-CSRF-Token``.
    """
    token = secrets.token_urlsafe(32)
    return token, token


def csrf_verify(cookie_value: str | None, header_value: str | None) -> bool:
    """Сравнить cookie и хэдер CSRF в постоянном времени.

    Пустое значение с любой стороны — сразу False (нет обоих токенов →
    запрос не прошёл проверку).
    """
    if not cookie_value or not header_value:
        return False
    return hmac.compare_digest(cookie_value.encode("utf-8"), header_value.encode("utf-8"))


# --- Cookie сессии -----------------------------------------------------------


def set_session_cookie(
    response: Response, token: str, *, secure: bool, max_age: int = 12 * 3600
) -> None:
    """Поставить cookie сессии с безопасными флагами.

    ``HttpOnly`` — токен не виден JS; ``Secure`` — только по HTTPS (передаётся
    явно из настройки, по умолчанию вне dev включён); ``SameSite=Lax``;
    ``Path=/`` — на весь сайт.
    """
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Удалить cookie сессии (выход из аккаунта)."""
    response.delete_cookie(SESSION_COOKIE, path="/")


# --- Защита от cross-origin POST ---------------------------------------------


def _normalize_origin(value: str) -> str | None:
    """Свести origin к виду ``scheme://host[:port]`` в нижнем регистре.

    Путь, query и хвостовой слэш отбрасываются; неполный/битый URL → None.
    """
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def origin_allowed(
    origin: str | None, host: str | None, *, allowed: set[str] | None = None
) -> bool:
    """Пропускать ли POST/запрос с таким ``Origin`` для данного ``Host``.

    Сравниваются scheme+host. Если передан ``allowed`` (набор разрешённых
    origin'ов), проверяется вхождение в него; иначе разрешены ``http`` и
    ``https`` с тем же host, что в заголовке ``Host``. Отсутствие ``Origin``
    трактуется как запрет: браузер всегда шлёт ``Origin`` для POST, а его
    отсутствие — признак нестандартного клиента либо чужого контекста.
    """
    if not origin:
        return False
    normalized = _normalize_origin(origin)
    if normalized is None:
        return False
    if allowed is not None:
        candidates = {norm for item in allowed if (norm := _normalize_origin(item)) is not None}
        return normalized in candidates
    if not host:
        return False
    host_l = host.strip().lower()
    return normalized in {f"http://{host_l}", f"https://{host_l}"}


# --- Security-заголовки ------------------------------------------------------


def apply_security_headers(response: Any, *, secure: bool = False) -> None:
    """Проставить базовые security-заголовки (HSTS — только при ``secure``)."""
    for name, value in _BASE_SECURITY_HEADERS.items():
        response.headers[name] = value
    if secure:
        name, value = _HSTS_HEADER
        response.headers[name] = value


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Middleware, добавляющий security-заголовки к каждому ответу.

    ``secure`` включает HSTS; на dev/HTTP его не ставят, иначе браузер
    запомнит HTTPS для домена и сломает локальную отладку.
    """

    def __init__(self, app: Any, *, secure: bool = False, private_api: bool = False) -> None:
        super().__init__(app)
        self.secure = secure
        self.private_api = private_api

    async def dispatch(self, request: Any, call_next: Any) -> Response:
        response = await call_next(request)
        apply_security_headers(response, secure=self.secure)
        if self.private_api:
            path = request.scope["path"]
            if path.startswith("/api/") and path not in {"/api/health", "/api/ready"}:
                response.headers.setdefault("Cache-Control", "private, no-store")
        return response
