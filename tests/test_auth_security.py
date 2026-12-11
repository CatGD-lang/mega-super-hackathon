"""Тесты Argon2id, токенов сессий, CSRF, cookie и security-заголовков.

Сеть и БД не нужны: проверяются чистые функции ``app.services.auth`` и
``web.security``. Тяжёлые Argon2-хэши считаются один раз в module-fixture,
чтобы весь файл укладывался в бюджет по времени.
"""

from __future__ import annotations

import pytest
from argon2 import PasswordHasher

from app.services import auth
from web import security

# --- Фикстуры с готовыми хэшами ---------------------------------------------


@pytest.fixture(scope="module")
def stored_hash() -> str:
    """Хэш пароля с «боевыми» параметрами Argon2id."""
    return auth.hash_password("CorrectHorse9")


@pytest.fixture(scope="module")
def legacy_hash() -> str:
    """«Старый» хэш с ослабленными параметрами — должен требовать перехэша."""
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1)
    return weak.hash("CorrectHorse9")


# --- Хэширование и проверка пароля -----------------------------------------


def test_hash_password_uses_argon2id(stored_hash: str) -> None:
    assert stored_hash.startswith("$argon2id$")
    # Параметры из констант действительно попали в закодированный хэш.
    assert f"m={auth.ARGON2_MEMORY_COST}" in stored_hash
    assert f"t={auth.ARGON2_TIME_COST}" in stored_hash
    assert f"p={auth.ARGON2_PARALLELISM}" in stored_hash


def test_verify_password_ok(stored_hash: str) -> None:
    result = auth.verify_password("CorrectHorse9", stored_hash)
    assert result.ok is True
    assert result.needs_rehash is False


def test_verify_password_bad(stored_hash: str) -> None:
    result = auth.verify_password("wrong-password", stored_hash)
    assert result.ok is False
    assert result.needs_rehash is False


@pytest.mark.parametrize("broken", ["", "garbage", "pbkdf2_sha256$120000$aa$bb", None])
def test_verify_password_broken_hash_does_not_raise(broken: object) -> None:
    # Битый формат или не строка — исключение наружу не летит, просто ok=False.
    result = auth.verify_password("whatever", broken)  # type: ignore[arg-type]
    assert result.ok is False
    assert result.needs_rehash is False


def test_verify_password_flags_needs_rehash(legacy_hash: str) -> None:
    result = auth.verify_password("CorrectHorse9", legacy_hash)
    assert result.ok is True
    assert result.needs_rehash is True


def test_needs_rehash(stored_hash: str, legacy_hash: str) -> None:
    assert auth.needs_rehash(legacy_hash) is True
    assert auth.needs_rehash(stored_hash) is False
    # Нераспознанный хэш не считается «устаревшим».
    assert auth.needs_rehash("not-a-hash") is False


def test_same_password_gets_different_salts(stored_hash: str) -> None:
    another = auth.hash_password("CorrectHorse9")
    assert another != stored_hash
    # Оба хэша валидны для одного и того же пароля.
    assert auth.verify_password("CorrectHorse9", another).ok is True
    assert auth.verify_password("CorrectHorse9", stored_hash).ok is True


# --- Токены сессий ----------------------------------------------------------


def test_new_session_token_unique_and_long() -> None:
    tokens = {auth.new_session_token() for _ in range(20)}
    assert len(tokens) == 20
    for token in tokens:
        assert len(token) >= 40


def test_hash_session_token_deterministic_and_differs() -> None:
    token = auth.new_session_token()
    digest = auth.hash_session_token(token)
    assert digest == auth.hash_session_token(token)
    assert digest != token
    assert len(digest) == 64
    int(digest, 16)  # корректный hex


def test_token_fingerprint_is_short_hash_prefix() -> None:
    token = auth.new_session_token()
    assert auth.token_fingerprint(token) == auth.hash_session_token(token)[:8]
    assert len(auth.token_fingerprint(token)) == 8


# --- Стойкость пароля -------------------------------------------------------


@pytest.mark.parametrize("weak", ["short", "", "123456", "Password", "qwerty", "letmein"])
def test_password_strength_rejects_weak(weak: str) -> None:
    ok, reason = auth.password_strength(weak)
    assert ok is False
    assert reason


@pytest.mark.parametrize("strong", ["CorrectHorse9", "Str0ng-Пароль", "zx81Qwerty"])
def test_password_strength_accepts_strong(strong: str) -> None:
    ok, reason = auth.password_strength(strong)
    assert ok is True
    assert reason == ""


# --- CSRF -------------------------------------------------------------------


def test_csrf_match() -> None:
    cookie, header = security.csrf_issue()
    assert cookie == header
    assert security.csrf_verify(cookie, header) is True


def test_csrf_mismatch() -> None:
    cookie, _ = security.csrf_issue()
    assert security.csrf_verify(cookie, "another-token") is False


@pytest.mark.parametrize(
    ("cookie", "header"),
    [(None, "x"), ("x", None), ("", ""), (None, None)],
)
def test_csrf_rejects_empty(cookie: str | None, header: str | None) -> None:
    assert security.csrf_verify(cookie, header) is False


# --- Cookie сессии ----------------------------------------------------------


def _set_cookie(response: object) -> str:
    return response.headers["set-cookie"]  # type: ignore[attr-defined]


def test_set_session_cookie_secure_flags() -> None:
    from starlette.responses import Response

    response = Response()
    security.set_session_cookie(response, "tok-123", secure=True, max_age=3600)
    raw = _set_cookie(response)
    assert raw.startswith(f"{security.SESSION_COOKIE}=tok-123")
    assert "HttpOnly" in raw
    assert "Secure" in raw
    assert "SameSite=lax" in raw
    assert "Path=/" in raw
    assert "Max-Age=3600" in raw


def test_set_session_cookie_no_secure_in_dev() -> None:
    from starlette.responses import Response

    response = Response()
    security.set_session_cookie(response, "tok", secure=False, max_age=60)
    assert "Secure" not in _set_cookie(response)


def test_clear_session_cookie_expires() -> None:
    from starlette.responses import Response

    response = Response()
    security.clear_session_cookie(response)
    raw = _set_cookie(response)
    assert raw.startswith(f"{security.SESSION_COOKIE}=")
    assert "Max-Age=0" in raw


# --- Origin ---------------------------------------------------------------


def test_origin_allowed_matches_host() -> None:
    host = "portal.example:8090"
    assert security.origin_allowed(f"https://{host}", host) is True
    assert security.origin_allowed(f"http://{host}", host) is True
    assert security.origin_allowed(f"https://{host}/some/path", host) is True
    assert security.origin_allowed("https://evil.example", host) is False
    assert security.origin_allowed(None, host) is False
    assert security.origin_allowed("not a url", host) is False


def test_origin_allowed_explicit_set() -> None:
    allowed = {"https://app.example"}
    assert security.origin_allowed("https://app.example", "ignored", allowed=allowed) is True
    assert security.origin_allowed("https://app.example/", "x", allowed=allowed) is True
    assert security.origin_allowed("http://app.example", "x", allowed=allowed) is False
    assert security.origin_allowed("https://evil.example", "x", allowed=allowed) is False


# --- Security-заголовки -----------------------------------------------------


def test_apply_security_headers_base() -> None:
    from starlette.responses import Response

    response = Response()
    security.apply_security_headers(response, secure=False)
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert "Permissions-Policy" in response.headers
    assert "Strict-Transport-Security" not in response.headers


def test_apply_security_headers_hsts_only_when_secure() -> None:
    from starlette.responses import Response

    response = Response()
    security.apply_security_headers(response, secure=True)
    assert "Strict-Transport-Security" in response.headers
    assert "max-age=" in response.headers["Strict-Transport-Security"]


async def test_security_headers_middleware() -> None:
    from starlette.responses import Response

    async def call_next(request: object) -> Response:
        return Response("ok")

    # app не вызывается: dispatch подменяет call_next, поэтому подойдёт заглушка.
    middleware = security.SecurityHeadersMiddleware(
        app=lambda scope, receive, send: None, secure=True
    )
    response = await middleware.dispatch(object(), call_next)
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "Strict-Transport-Security" in response.headers


async def test_security_headers_middleware_insecure_omits_hsts() -> None:
    from starlette.responses import Response

    async def call_next(request: object) -> Response:
        return Response("ok")

    middleware = security.SecurityHeadersMiddleware(
        app=lambda scope, receive, send: None, secure=False
    )
    response = await middleware.dispatch(object(), call_next)
    assert "Strict-Transport-Security" not in response.headers
