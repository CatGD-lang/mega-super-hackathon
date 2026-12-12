"""Тесты рантайма сайта: ``web/runtime.py``.

Проверяем ровно то, что легко сломать: request-id в ответе, security-заголовки,
защиту небезопасных методов по ``Origin`` и double-submit CSRF, а также
готовностный ``LegacyProbe`` для SQLite-демо. Сеть и БД не нужны.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.runtime import CrossOriginGuard, LegacyProbe, RequestIdMiddleware, install


def _app(**kwargs) -> FastAPI:
    """Мини-приложение с одним POST-роутом и рантаймом из аргументов."""
    app = FastAPI()
    app.add_middleware(CrossOriginGuard, **kwargs)

    @app.get("/ping")
    async def ping() -> dict[str, str]:  # pragma: no cover - тривиально
        return {"ok": "1"}

    @app.post("/act")
    async def act() -> dict[str, str]:  # pragma: no cover - тривиально
        return {"done": "1"}

    return app


# --- request-id -------------------------------------------------------------


def test_request_id_is_echoed_and_generated():
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "1"}

    client = TestClient(app)
    got = client.get("/ping", headers={"x-request-id": "abc-123"})
    assert got.headers["x-request-id"] == "abc-123"
    generated = client.get("/ping")
    assert len(generated.headers["x-request-id"]) >= 8


def test_install_adds_security_headers_and_ready(tmp_path: Path):
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "1"}

    install(app, probe=lambda: LegacyProbe(tmp_path / "bot.db"))
    client = TestClient(app)
    got = client.get("/ping")
    assert got.status_code == 200
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["x-frame-options"] == "DENY"
    assert "strict-transport-security" not in got.headers  # secure=False
    assert client.get("/metrics").status_code == 200
    ready = client.get("/api/ready")
    assert ready.status_code == 503  # файла базы нет
    assert ready.json()["status"] == "degraded"


def test_ready_is_ok_when_probe_is_alive(tmp_path: Path):
    db_file = tmp_path / "bot.db"
    db_file.write_bytes(b"")
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "1"}

    install(app, probe=lambda: LegacyProbe(db_file))
    ready = TestClient(app).get("/api/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ok"


def test_hsts_only_when_secure():
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "1"}

    install(app, secure=True, with_ready=False)
    got = TestClient(app).get("/ping")
    assert got.headers["strict-transport-security"].startswith("max-age=")


# --- Origin guard ----------------------------------------------------------


def test_post_without_origin_is_allowed():
    """curl/тесты/сервис-сервис не шлют Origin — их не блокируем."""
    response = TestClient(_app()).post("/act")
    assert response.status_code == 200


def test_post_same_origin_is_allowed():
    client = TestClient(_app(), base_url="http://testserver")
    response = client.post("/act", headers={"origin": "http://testserver"})
    assert response.status_code == 200


def test_post_cross_origin_is_rejected():
    client = TestClient(_app(), base_url="http://testserver")
    response = client.post("/act", headers={"origin": "http://evil.example"})
    assert response.status_code == 403
    assert response.json()["detail"]


@pytest.mark.parametrize("origin", ["null", "http://testserver:8443", "https://testserver.evil"])
def test_post_suspicious_origin_is_rejected(origin: str):
    client = TestClient(_app(), base_url="http://testserver")
    assert client.post("/act", headers={"origin": origin}).status_code == 403


def test_post_allowed_origin_whitelist():
    guard = _app(allowed={"https://portal.example"})
    client = TestClient(guard, base_url="http://testserver")
    assert client.post("/act", headers={"origin": "https://portal.example"}).status_code == 200
    assert client.post("/act", headers={"origin": "http://testserver"}).status_code == 403


def test_get_is_not_origin_checked():
    client = TestClient(_app(), base_url="http://testserver")
    assert client.get("/ping", headers={"origin": "http://evil.example"}).status_code == 200


# --- CSRF double-submit ----------------------------------------------------


def test_csrf_requires_pair_on_post():
    client = TestClient(_app(csrf=True), base_url="http://testserver")
    assert client.post("/act").status_code == 403


def test_csrf_cookie_issued_on_get_and_accepted_on_post():
    client = TestClient(_app(csrf=True), base_url="http://testserver")
    first = client.get("/ping")
    token = first.cookies.get("portal_csrf")
    assert token, "на GET должна выдаваться CSRF-cookie"
    ok = client.post("/act", headers={"x-csrf-token": token})
    assert ok.status_code == 200


def test_csrf_mismatch_rejected():
    client = TestClient(_app(csrf=True), base_url="http://testserver")
    token = client.get("/ping").cookies.get("portal_csrf")
    assert client.post("/act", headers={"x-csrf-token": "wrong-token"}).status_code == 403
    assert token


def test_csrf_does_not_reissue_cookie():
    client = TestClient(_app(csrf=True), base_url="http://testserver")
    client.get("/ping")
    second = client.get("/ping")
    assert "portal_csrf" not in second.cookies


def test_broken_cookie_header_does_not_crash():
    """Битый Cookie-заголовок — просто «нет пары», без 500."""
    client = TestClient(_app(csrf=True), base_url="http://testserver")
    response = client.post("/act", headers={"cookie": "portal_csrf="})
    assert response.status_code == 403


# --- LegacyProbe -----------------------------------------------------------


async def test_legacy_probe_reports_backend_and_ping(tmp_path: Path):
    missing = LegacyProbe(tmp_path / "nope.db")
    assert missing.backend == "sqlite"
    assert await missing.ping() is False
    existing = tmp_path / "bot.db"
    existing.write_bytes(b"")
    assert await LegacyProbe(existing).ping() is True


async def test_legacy_probe_uses_custom_check(tmp_path: Path):
    async def always_true() -> bool:
        return True

    probe = LegacyProbe(tmp_path / "nope.db", check=always_true)
    assert await probe.ping() is True
