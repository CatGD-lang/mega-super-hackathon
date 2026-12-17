"""Инварианты безопасности Phylax Chat Manager: Argon2id, сессии, CSRF, cookie, webhook, логи.

Файл — «сторожевой» набор: он не проверяет прикладную логику портала, а
фиксирует свойства, которые обязаны сохраняться при любых правках кода:

* пароль хранится только как самодостаточный Argon2id-хэш (плейнтекста нет);
* токен сессии — 32 байта энтропии, в «БД-представлении» только sha256;
* сравнение секретов и CSRF-токенов идёт через ``hmac.compare_digest``;
* CSRF-схема double-submit не пропускает запрос без пары cookie+заголовок;
* cookie сессии уходит с ``HttpOnly``/``Secure``/``SameSite``/``Path=/`` и без
  логина/пароля в значении;
* любой ответ несёт security-заголовки, HSTS — только поверх HTTPS;
* webhook без валидного секрета не доходит до дедупа и шардов;
* JSON-логгер не выносит секреты из ``extra``.

Сеть и Postgres не нужны: только ``TestClient`` и чистые функции. Argon2-хэши
дорогие (~60 мс), поэтому считаются один раз в module-scope фикстуре — иначе
файл выходит за бюджет по времени.

Тесты с ``xfail(strict=True)`` описывают найденные слабые места: они зелёные,
пока дефект есть; после исправления pytest потребует снять маркер — это и есть
сигнал «инвариант заработал».
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import string

import pytest

pytest.importorskip("argon2", reason="Argon2id требует argon2-cffi")
pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
pytest.importorskip("httpx", reason="TestClient требует httpx")

from argon2 import PasswordHasher  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.responses import Response  # noqa: E402

from app.observability.logging import (  # noqa: E402
    EXTRA_ALLOWLIST,
    JsonFormatter,
    SlowQueryLogger,
)
from app.services import auth  # noqa: E402
from app.transport import webhook  # noqa: E402
from app.transport.dedup import MemoryDedup  # noqa: E402
from app.transport.shards import ShardRouter  # noqa: E402
from app.transport.webhook import (  # noqa: E402
    ACCEPTED,
    DUPLICATE,
    INVALID,
    UNAUTHORIZED,
    WebhookReceiver,
    verify_secret,
)
from web import security  # noqa: E402

# --- Константы сценариев ------------------------------------------------------

PASSWORD = "CorrectHorse9-Battery"
PORTAL_PASSWORD = "secret123"  # проходит portal.check_password_strength
SECRET = "s3cr3t-webhook-value"
TELEGRAM_ID = 424242
BOT_ID = 11
CHAT_ID = -1001234567890

_URLSAFE_CHARS = frozenset(string.ascii_letters + string.digits + "-_")
_SENSITIVE_KEYS = ("password", "token", "authorization", "secret", "api_key")


# --- Sec A: Argon2id ----------------------------------------------------------


@pytest.fixture(scope="module")
def stored_hash() -> str:
    """Argon2id-хэш «боевого» пароля — считается один раз на весь файл."""
    return auth.hash_password(PASSWORD)


def _decoded_len(segment: str) -> int:
    """Длина base64-сегмента PHC-строки в байтах (паддинг в формате опущен)."""
    return len(base64.b64decode(segment + "=" * (-len(segment) % 4)))


def test_password_hash_is_argon2id_with_current_params(stored_hash: str) -> None:
    assert stored_hash.startswith("$argon2id$v=19$")
    params = f"m={auth.ARGON2_MEMORY_COST},t={auth.ARGON2_TIME_COST},p={auth.ARGON2_PARALLELISM}"
    assert params in stored_hash


def test_password_hash_keeps_no_plaintext(stored_hash: str) -> None:
    assert PASSWORD not in stored_hash
    assert PASSWORD.lower() not in stored_hash.lower()
    # PHC-строка самодостаточна: алгоритм/версия/параметры/соль/значение.
    assert stored_hash.count("$") == 5


def test_password_hash_sizes_match_constants(stored_hash: str) -> None:
    salt = stored_hash.split("$")[4]
    digest = stored_hash.split("$")[5]
    assert _decoded_len(salt) == auth.ARGON2_SALT_LEN
    assert _decoded_len(digest) == auth.ARGON2_HASH_LEN


def test_verify_password_only_accepts_exact_password(stored_hash: str) -> None:
    assert auth.verify_password(PASSWORD, stored_hash).ok is True
    for wrong in ("", PASSWORD + " ", PASSWORD.lower(), PASSWORD[:-1]):
        assert auth.verify_password(wrong, stored_hash).ok is False


def test_current_hash_needs_no_rehash(stored_hash: str) -> None:
    assert auth.needs_rehash(stored_hash) is False
    assert auth.verify_password(PASSWORD, stored_hash).needs_rehash is False
    legacy = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
    assert auth.needs_rehash(legacy) is True


def test_same_password_gets_unique_salt(stored_hash: str) -> None:
    another = auth.hash_password(PASSWORD)
    assert another != stored_hash
    # Разные соли при одинаковом пароле: радужные таблицы бесполезны.
    assert another.split("$")[4] != stored_hash.split("$")[4]
    assert auth.verify_password(PASSWORD, another).ok is True


@pytest.mark.parametrize("weak", ["short", "", "123456", "Password", "qwerty"])
def test_weak_password_rejected(weak: str) -> None:
    ok, reason = auth.password_strength(weak)
    assert ok is False
    assert reason


@pytest.mark.parametrize("strong", [PASSWORD, "zx81-Qwerty", "Стойкий7пароль"])
def test_strong_password_accepted(strong: str) -> None:
    assert auth.password_strength(strong) == (True, "")


# --- Sec B: токены сессий -----------------------------------------------------


def test_session_token_has_enough_entropy() -> None:
    tokens = [auth.new_session_token() for _ in range(32)]
    assert len(set(tokens)) == 32
    for token in tokens:
        # 32 байта в base64url без паддинга — минимум 43 символа.
        assert len(token) >= 43
        assert set(token) <= _URLSAFE_CHARS


def test_session_token_is_not_stored_verbatim() -> None:
    token = auth.new_session_token()
    digest = auth.hash_session_token(token)
    assert digest != token
    assert token not in digest
    assert len(digest) == 64
    assert digest == hashlib.sha256(token.encode("utf-8")).hexdigest()
    int(digest, 16)  # корректный hex


def test_session_token_hash_is_stable() -> None:
    token = auth.new_session_token()
    assert auth.hash_session_token(token) == auth.hash_session_token(token)
    assert auth.hash_session_token(token) != auth.hash_session_token(auth.new_session_token())


def test_token_fingerprint_is_loggable_prefix() -> None:
    token = auth.new_session_token()
    fingerprint = auth.token_fingerprint(token)
    assert fingerprint == auth.hash_session_token(token)[:8]
    assert len(fingerprint) == 8
    assert token not in fingerprint


def test_session_ttl_is_bounded() -> None:
    assert 0 < auth.SESSION_TTL_SECONDS <= 24 * 3600
    assert auth.SESSION_TTL_SECONDS % 3600 == 0


# --- Sec C: CSRF (double-submit) ---------------------------------------------


def test_csrf_issue_returns_matching_pair() -> None:
    cookie, header = security.csrf_issue()
    assert cookie == header
    assert len(cookie) >= 43
    assert set(cookie) <= _URLSAFE_CHARS
    assert security.csrf_verify(cookie, header) is True


def test_csrf_issue_never_reuses_token() -> None:
    tokens = {security.csrf_issue()[0] for _ in range(20)}
    assert len(tokens) == 20


@pytest.mark.parametrize(
    ("cookie", "header"),
    [(None, "x"), ("x", None), ("", ""), (None, None), ("", "x"), ("x", "")],
)
def test_csrf_requires_both_parts(cookie: str | None, header: str | None) -> None:
    assert security.csrf_verify(cookie, header) is False


def test_csrf_rejects_foreign_or_mutated_header() -> None:
    cookie, _ = security.csrf_issue()
    _, foreign = security.csrf_issue()
    assert security.csrf_verify(cookie, foreign) is False
    assert security.csrf_verify(cookie, cookie + " ") is False
    assert security.csrf_verify(cookie, cookie[:-1]) is False
    assert security.csrf_verify(cookie, cookie.upper()) is False


def test_csrf_compare_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сравнение обязано идти через ``hmac.compare_digest``, а не ``==``."""
    calls: list[tuple[object, object]] = []
    original = security.hmac.compare_digest

    def spy(left: object, right: object) -> bool:
        calls.append((left, right))
        return original(left, right)

    monkeypatch.setattr(security.hmac, "compare_digest", spy)
    cookie, header = security.csrf_issue()
    assert security.csrf_verify(cookie, header) is True
    assert len(calls) == 1


def build_csrf_app() -> FastAPI:
    """Мини-приложение с double-submit CSRF: проверка схемы через реальный HTTP."""
    app = FastAPI()

    @app.get("/csrf")
    async def issue() -> Response:
        response = JSONResponse({"ok": True})
        cookie, header = security.csrf_issue()
        # CSRF-cookie намеренно читаема из JS (HttpOnly=False) — это часть схемы.
        response.set_cookie(security.CSRF_COOKIE, cookie, httponly=False, samesite="lax", path="/")
        response.headers[security.CSRF_HEADER] = header
        return response

    @app.post("/submit")
    async def submit(request: Request) -> Response:
        allowed = security.csrf_verify(
            request.cookies.get(security.CSRF_COOKIE),
            request.headers.get(security.CSRF_HEADER),
        )
        if not allowed:
            return JSONResponse({"detail": "csrf"}, status_code=403)
        return JSONResponse({"ok": True})

    return app


@pytest.fixture
def csrf_client() -> TestClient:
    return TestClient(build_csrf_app())


def test_csrf_post_without_token_is_rejected(csrf_client: TestClient) -> None:
    assert csrf_client.post("/submit").status_code == 403
    assert csrf_client.post("/submit", headers={security.CSRF_HEADER: ""}).status_code == 403


def test_csrf_post_with_correct_pair_passes(csrf_client: TestClient) -> None:
    issued = csrf_client.get("/csrf")
    token = issued.headers[security.CSRF_HEADER]
    assert csrf_client.cookies.get(security.CSRF_COOKIE) == token
    response = csrf_client.post("/submit", headers={security.CSRF_HEADER: token})
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_csrf_cookie_mismatch_is_rejected(csrf_client: TestClient) -> None:
    issued = csrf_client.get("/csrf")
    good = issued.headers[security.CSRF_HEADER]
    # Заголовок из другой выдачи, cookie осталась прежней — классический подлог.
    _, foreign = security.csrf_issue()
    assert csrf_client.post("/submit", headers={security.CSRF_HEADER: foreign}).status_code == 403
    # Cookie подменили, заголовок оставили «правильный».
    csrf_client.cookies.set(security.CSRF_COOKIE, foreign)
    assert csrf_client.post("/submit", headers={security.CSRF_HEADER: good}).status_code == 403


def test_csrf_cookie_flag_is_js_readable(csrf_client: TestClient) -> None:
    raw = csrf_client.get("/csrf").headers["set-cookie"].lower()
    assert "httponly" not in raw
    assert "samesite=lax" in raw
    assert "path=/" in raw


# --- Sec D: cookie сессии -----------------------------------------------------


def build_cookie_app(token: str, *, secure: bool) -> FastAPI:
    """Мини-приложение вокруг ``set_session_cookie``/``clear_session_cookie``."""
    app = FastAPI()

    @app.get("/login")
    async def login() -> Response:
        response = JSONResponse({"ok": True})
        security.set_session_cookie(response, token, secure=secure, max_age=3600)
        return response

    @app.get("/logout")
    async def logout() -> Response:
        response = JSONResponse({"ok": True})
        security.clear_session_cookie(response)
        return response

    return app


def test_session_cookie_has_all_protective_flags() -> None:
    token = auth.new_session_token()
    client = TestClient(build_cookie_app(token, secure=True))
    raw = client.get("/login").headers["set-cookie"]
    lowered = raw.lower()
    assert lowered.startswith(f"{security.SESSION_COOKIE}={token}".lower())
    assert "httponly" in lowered
    assert "secure" in lowered
    assert "samesite=lax" in lowered or "samesite=strict" in lowered
    assert "path=/" in lowered
    assert "max-age=3600" in lowered


def test_session_cookie_value_is_only_opaque_token() -> None:
    token = auth.new_session_token()
    client = TestClient(build_cookie_app(token, secure=True))
    raw = client.get("/login").headers["set-cookie"]
    value = client.cookies.get(security.SESSION_COOKIE)
    # Значение cookie — ровно токен: ни логина, ни пароля, ни telegram_id.
    assert value == token
    assert PASSWORD not in raw
    assert PORTAL_PASSWORD not in raw
    assert str(TELEGRAM_ID) not in value


def test_session_cookie_omits_secure_only_in_dev() -> None:
    client = TestClient(build_cookie_app("dev-token", secure=False))
    assert "secure" not in client.get("/login").headers["set-cookie"].lower()


def test_clear_session_cookie_expires_on_root_path() -> None:
    client = TestClient(build_cookie_app("tok", secure=True))
    lowered = client.get("/logout").headers["set-cookie"].lower()
    assert lowered.startswith(f"{security.SESSION_COOKIE}=")
    assert "max-age=0" in lowered
    assert "path=/" in lowered


@pytest.fixture
async def portal_client(db) -> TestClient:
    """TestClient боевого ``web.app`` на временной SQLite с одним аккаунтом."""
    from app.services import portal
    from web.app import create_app

    await portal.register_account(db, TELEGRAM_ID, "portal@example.com", PORTAL_PASSWORD)
    cur = await db.execute("PRAGMA database_list")
    path = (await cur.fetchall())[0]["file"]
    # Прод-режим: cookie сессии обязана быть Secure (флаг SHIELD_COOKIE_SECURE).
    return TestClient(create_app(path, secure_cookies=True), base_url="https://testserver")


def test_app_login_cookie_carries_secure(portal_client: TestClient) -> None:
    # Production inline login needs a same-origin request and a double-submit pair.
    portal_client.get("/api/auth/me")
    response = portal_client.post(
        "/api/auth/login",
        json={"telegram_id": TELEGRAM_ID, "password": PORTAL_PASSWORD},
        headers={
            "Origin": str(portal_client.base_url).rstrip("/"),
            security.CSRF_HEADER: portal_client.cookies[security.CSRF_COOKIE],
        },
    )
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "path=/" in cookie


# --- Sec E: Origin ------------------------------------------------------------


def test_origin_allowed_for_same_host() -> None:
    host = "portal.example:8090"
    assert security.origin_allowed(f"https://{host}", host) is True
    assert security.origin_allowed(f"http://{host}", host) is True
    assert security.origin_allowed(f"https://{host}/login?next=1", host) is True
    assert security.origin_allowed("HTTPS://Portal.Example:8090", host) is True


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "https://portal.example.evil.example",
        "https://evil-portal.example:8090",
        "https://portal.example",  # другой порт
        "https://portal.example:8443",
        "null",
        "not a url",
        "",
        None,
    ],
)
def test_origin_denied_for_foreign_value(origin: str | None) -> None:
    assert security.origin_allowed(origin, "portal.example:8090") is False


def test_origin_denied_without_host() -> None:
    assert security.origin_allowed("https://portal.example", None) is False
    assert security.origin_allowed("https://portal.example", "") is False


def test_origin_explicit_allowlist() -> None:
    allowed = {"https://app.example"}
    assert security.origin_allowed("https://app.example", "ignored", allowed=allowed) is True
    assert security.origin_allowed("https://app.example/", "ignored", allowed=allowed) is True
    assert security.origin_allowed("http://app.example", "ignored", allowed=allowed) is False
    assert security.origin_allowed("https://app.example:444", "ignored", allowed=allowed) is False
    assert security.origin_allowed(None, "ignored", allowed=allowed) is False
    # Пустой allowlist = запрещено всё (а не «разрешено всё»).
    assert security.origin_allowed("https://app.example", "ignored", allowed=set()) is False


# --- Sec F: security-заголовки ------------------------------------------------


def build_headers_app(*, secure: bool) -> FastAPI:
    """Приложение с ``SecurityHeadersMiddleware`` — как в боевой сборке."""
    app = FastAPI()
    app.add_middleware(security.SecurityHeadersMiddleware, secure=secure)

    @app.get("/ok")
    async def ok() -> dict[str, bool]:
        return {"ok": True}

    return app


@pytest.mark.parametrize("path", ["/ok", "/missing"])
def test_security_headers_on_every_response(path: str) -> None:
    client = TestClient(build_headers_app(secure=False))
    response = client.get(path)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"].upper() in {"DENY", "SAMEORIGIN"}
    assert response.headers["referrer-policy"]
    assert "permissions-policy" in response.headers
    # На dev/HTTP HSTS не ставим: иначе браузер «запомнит» https для localhost.
    assert "strict-transport-security" not in response.headers


def test_hsts_only_when_served_over_https() -> None:
    client = TestClient(build_headers_app(secure=True))
    hsts = client.get("/ok").headers["strict-transport-security"]
    assert "max-age=" in hsts
    assert int(hsts.split("max-age=")[1].split(";")[0]) >= 31_536_000


def test_security_headers_applied_by_middleware_not_endpoint() -> None:
    """Заголовки ставит middleware — эндпоинт о них не знает."""
    client = TestClient(build_headers_app(secure=True))
    first = client.get("/ok").headers
    second = client.get("/missing").headers
    for name in ("x-content-type-options", "x-frame-options", "referrer-policy"):
        assert first[name] == second[name]


# --- Sec G: webhook-секрет ----------------------------------------------------


def make_receiver(*, secret: str | None = SECRET) -> WebhookReceiver:
    """Приёмник с одним шардом и дедупом в памяти: без БД и без сети."""
    return WebhookReceiver(ShardRouter(1), MemoryDedup(), secret=secret)


def update_payload(update_id: int) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1_700_000_000,
            "chat": {"id": CHAT_ID, "type": "group"},
            "text": "привет",
        },
    }


def test_verify_secret_accepts_only_exact_value() -> None:
    assert verify_secret(SECRET, SECRET) is True
    for wrong in (SECRET + "x", SECRET[:-1], SECRET.upper(), "", " ", SECRET.replace("s", "S")):
        assert verify_secret(wrong, SECRET) is False


def test_verify_secret_requires_header() -> None:
    assert verify_secret(None, SECRET) is False


def test_verify_secret_dev_mode_allows_but_warns(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Warning пишется один раз на процесс — сбрасываем флаг перед тестом.
    from app.transport import webhook as webhook_module

    monkeypatch.setattr(webhook_module, "_warned_no_secret", False)
    with caplog.at_level(logging.WARNING, logger="app.transport.webhook"):
        assert verify_secret(None, None) is True
        assert verify_secret("any", None) is True
    assert any("secret" in record.getMessage() for record in caplog.records)


def test_verify_secret_compare_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Секрет сравнивается через ``hmac.compare_digest``, а не через ``==``."""
    calls: list[tuple[object, object]] = []
    original = webhook.hmac.compare_digest

    def spy(left: object, right: object) -> bool:
        calls.append((left, right))
        return original(left, right)

    monkeypatch.setattr(webhook.hmac, "compare_digest", spy)
    assert verify_secret(SECRET, SECRET) is True
    assert verify_secret("wrong", SECRET) is False
    assert len(calls) == 2


async def test_webhook_without_valid_secret_is_unauthorized() -> None:
    receiver = make_receiver()
    assert (await receiver.handle(BOT_ID, update_payload(1), None)).status == UNAUTHORIZED
    assert (await receiver.handle(BOT_ID, update_payload(2), "wrong")).status == UNAUTHORIZED
    assert (await receiver.handle(BOT_ID, update_payload(3), "")).status == UNAUTHORIZED


async def test_unauthorized_update_does_not_consume_dedup() -> None:
    """Отказ по секрету не «съедает» update_id: легитимный повтор пройдёт."""
    receiver = make_receiver()
    payload = update_payload(7)
    assert (await receiver.handle(BOT_ID, payload, "wrong")).status == UNAUTHORIZED
    assert (await receiver.handle(BOT_ID, payload, SECRET)).status == ACCEPTED


async def test_webhook_accepts_valid_update_once() -> None:
    receiver = make_receiver()
    payload = update_payload(9)
    assert (await receiver.handle(BOT_ID, payload, SECRET)).status == ACCEPTED
    assert (await receiver.handle(BOT_ID, payload, SECRET)).status == DUPLICATE


async def test_webhook_rejects_malformed_payload_with_valid_secret() -> None:
    receiver = make_receiver()
    assert (await receiver.handle(BOT_ID, {"no_update_id": 1}, SECRET)).status == INVALID


async def test_webhook_dev_mode_processes_without_secret(caplog: pytest.LogCaptureFixture) -> None:
    receiver = make_receiver(secret=None)
    with caplog.at_level(logging.WARNING, logger="app.transport.webhook"):
        result = await receiver.handle(BOT_ID, update_payload(11), None)
    assert result.status == ACCEPTED


# --- Sec H: логи без утечек ---------------------------------------------------


def make_record(
    msg: str, args: tuple[object, ...] = (), extra: dict[str, object] | None = None
) -> logging.LogRecord:
    """Собрать ``LogRecord`` так, как это делает ``logger.info(..., extra=...)``."""
    record = logging.LogRecord("shield.test", logging.INFO, __file__, 1, msg, args, None)
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return record


def test_sensitive_keys_are_not_allowlisted() -> None:
    assert set(_SENSITIVE_KEYS).isdisjoint(EXTRA_ALLOWLIST)


def test_json_formatter_drops_sensitive_extra() -> None:
    values = {
        "password": PORTAL_PASSWORD,
        "token": auth.new_session_token(),
        "authorization": "Bearer abc.def.ghi",
        "secret": SECRET,
        "api_key": "k-0123456789",
    }
    raw = JsonFormatter().format(make_record("login", extra=values))
    payload = json.loads(raw)
    for key in values:
        assert key not in payload
    for value in values.values():
        assert value not in raw
    # Одна запись — одна строка JSON.
    assert len(raw.splitlines()) == 1


def test_json_formatter_keeps_allowlisted_fields() -> None:
    payload = json.loads(
        JsonFormatter().format(
            make_record("ok", extra={"event": "login", "user_id": 4242, "status": "ok"})
        )
    )
    assert payload["event"] == "login"
    assert payload["user_id"] == 4242
    assert payload["status"] == "ok"
    assert payload["level"] == "INFO"


def test_slow_query_logger_writes_hash_not_sql(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("shield.test.slow_query")
    sql = "SELECT * FROM portal_accounts WHERE password_hash = 'pbkdf2_sha256$120000$aa$bb'"
    with caplog.at_level(logging.WARNING, logger=logger.name):
        SlowQueryLogger(threshold_ms=0.0, logger=logger).log(sql, duration_ms=1.0, rows=2)
    assert caplog.records, "медленный запрос должен логироваться"
    record = caplog.records[0]
    assert record.getMessage() == "slow query"
    assert getattr(record, "query_hash", "")
    assert sql not in caplog.text
    assert "pbkdf2_sha256" not in caplog.text


def test_json_formatter_masks_secrets_inside_message() -> None:
    raw = JsonFormatter().format(
        make_record("вход password=%s token=%s", (PORTAL_PASSWORD, "opaque-token-value"))
    )
    assert PORTAL_PASSWORD not in raw
    assert "opaque-token-value" not in raw


def test_json_formatter_masks_query_string_in_path() -> None:
    raw = JsonFormatter().format(
        make_record("request", extra={"path": "/api/auth/me?token=SECRETVALUE"})
    )
    assert "SECRETVALUE" not in raw
