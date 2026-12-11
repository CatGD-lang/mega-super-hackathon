"""Тесты наблюдаемости: JSON-логи, request-id, метрики, /metrics, /api/ready, slow_query.

Все фикстуры/фабрики локальны для файла; ``tests/conftest.py`` не трогаем.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import time

import pytest

pytest.importorskip("fastapi", reason="наблюдаемость опирается на FastAPI")
pytest.importorskip("httpx", reason="TestClient требует httpx")
pytest.importorskip("prometheus_client", reason="метрики требуют prometheus_client")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.observability.context import (  # noqa: E402
    bind_request_id,
    current_request_id,
    new_request_id,
    request_id_var,
)
from app.observability.logging import (  # noqa: E402
    JsonFormatter,
    SlowQueryLogger,
    configure_logging,
)
from app.observability.metrics import (  # noqa: E402
    install,
    metrics_router,
    render_metrics,
)
from app.observability.ready import build_ready, ready_router  # noqa: E402


class FakeBundle:
    """Минимальная замена ``StoreBundle`` для проверки готовности."""

    def __init__(self, backend: str = "sqlite", ok: bool = True) -> None:
        self.backend = backend
        self._ok = ok

    async def ping(self) -> bool:
        return self._ok


@pytest.fixture
def clean_root():
    """Сохранить/восстановить обработчики и уровень корневого логгера."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        yield root
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


# --- Контекст request-id ----------------------------------------------------


def test_request_id_helpers() -> None:
    assert current_request_id() is None
    generated = new_request_id()
    assert generated and generated != new_request_id()
    token = request_id_var.set(generated)
    try:
        assert current_request_id() == generated
    finally:
        request_id_var.reset(token)


async def test_bind_request_id_sets_contextvar() -> None:
    seen: list[str | None] = []

    async def app(scope, receive, send) -> None:
        seen.append(current_request_id())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict:
        return {"type": "http.request"}

    async def send(message) -> None:  # noqa: ANN001 - ASGI send
        return None

    wrapped = bind_request_id(app)
    scope = {"type": "http", "headers": [(b"x-request-id", b"abc-123")]}
    await wrapped(scope, receive, send)
    assert seen == ["abc-123"]
    assert current_request_id() is None  # контекст восстановлен


# --- JSON-логи --------------------------------------------------------------


def test_json_log_parses_and_has_request_id() -> None:
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("test.observability.json")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    token = request_id_var.set("req-json-1")
    try:
        logger.info("готово", extra={"route": "/x", "status": 200, "secret": "не показывать"})
    finally:
        request_id_var.reset(token)

    raw = buffer.getvalue().strip()
    assert "\n" not in raw  # ровно одна строка
    payload = json.loads(raw)
    assert payload["msg"] == "готово"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test.observability.json"
    assert payload["request_id"] == "req-json-1"
    assert payload["route"] == "/x" and payload["status"] == 200
    assert "secret" not in payload  # вне allowlist
    assert "ts" in payload


def test_json_log_without_request_id() -> None:
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(JsonFormatter())
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "без запроса", None, None)
    handler.handle(record)
    assert json.loads(buffer.getvalue())["request_id"] is None


def test_configure_logging_is_idempotent(clean_root) -> None:
    configure_logging("DEBUG")
    configure_logging("DEBUG")
    marked = [h for h in clean_root.handlers if getattr(h, "_shield_observability", False)]
    assert len(marked) == 1
    assert clean_root.level == logging.DEBUG


def test_configure_logging_emits_json(clean_root) -> None:
    buffer = io.StringIO()
    configure_logging("INFO", stream=buffer, json=True)
    logging.getLogger("test.observability.configure").info("через configure")
    payload = json.loads(buffer.getvalue().strip())
    assert payload["msg"] == "через configure"
    assert payload["level"] == "INFO"


# --- Метрики ----------------------------------------------------------------


def _make_metrics_app() -> tuple[FastAPI, TestClient]:
    app = FastAPI()
    install(app)
    app.include_router(metrics_router())

    @app.get("/ping-demo")
    async def ping_demo() -> dict[str, bool]:
        return {"ok": True}

    return app, TestClient(app)


def test_metrics_middleware_increments() -> None:
    _app, client = _make_metrics_app()
    assert client.get("/ping-demo").status_code == 200

    body = render_metrics().decode("utf-8")
    assert re.search(
        r'http_requests_total\{method="GET",route="/ping-demo",status="200"\} [1-9]', body
    )
    assert re.search(
        r'http_request_duration_seconds_count\{method="GET",route="/ping-demo"\} [1-9]', body
    )


def test_metrics_endpoint_serves_prometheus_text() -> None:
    app, client = _make_metrics_app()
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# HELP" in response.text
    assert "http_requests_total" in response.text


def test_metrics_unmatched_route_label() -> None:
    _app, client = _make_metrics_app()
    assert client.get("/no-such-path").status_code == 404
    body = render_metrics().decode("utf-8")
    assert re.search(
        r'http_requests_total\{method="GET",route="unmatched",status="404"\} [1-9]', body
    )


# --- Готовность -------------------------------------------------------------


async def test_build_ready_ok() -> None:
    payload, status = await build_ready(FakeBundle(ok=True))
    assert status == 200
    assert payload["status"] == "ok"
    assert payload["backend"] == "sqlite"
    assert payload["checks"]["database"]["ok"] is True


async def test_build_ready_degraded_when_ping_false() -> None:
    payload, status = await build_ready(FakeBundle(backend="pg", ok=False))
    assert status == 503
    assert payload["status"] == "degraded"
    assert payload["checks"]["database"]["ok"] is False


async def test_build_ready_real_bundle(bundle) -> None:
    payload, status = await build_ready(bundle)
    assert status == 200
    assert payload["status"] == "ok"
    assert payload["backend"] == "sqlite"


async def test_build_ready_check_exception_is_degraded() -> None:
    async def boom() -> bool:
        raise RuntimeError("нет ответа")

    payload, status = await build_ready(FakeBundle(), extra_checks={"boom": boom()})
    assert status == 503
    check = payload["checks"]["boom"]
    assert check["ok"] is False
    assert "RuntimeError" in check["error"]


async def test_build_ready_timeout_does_not_hang() -> None:
    async def slow() -> bool:
        await asyncio.sleep(5)
        return True

    started = time.perf_counter()
    payload, status = await build_ready(FakeBundle(), extra_checks={"slow": slow()})
    elapsed = time.perf_counter() - started
    assert status == 503
    assert payload["checks"]["slow"]["ok"] is False
    assert payload["checks"]["slow"]["error"] == "timeout"
    assert elapsed < 3


def test_ready_router_ok_and_degraded() -> None:
    ok_app = FastAPI()
    ok_app.include_router(ready_router(lambda: FakeBundle(ok=True)))
    ok_resp = TestClient(ok_app).get("/api/ready")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "ok"

    bad_app = FastAPI()
    bad_app.include_router(ready_router(lambda: FakeBundle(backend="pg", ok=False)))
    bad_resp = TestClient(bad_app).get("/api/ready")
    assert bad_resp.status_code == 503
    assert bad_resp.json()["status"] == "degraded"


# --- Медленные запросы ------------------------------------------------------


def test_slow_query_logs_at_zero_threshold(caplog) -> None:
    sql = "SELECT * FROM events WHERE id = ?"
    slow = SlowQueryLogger(threshold_ms=0)
    with caplog.at_level(logging.WARNING, logger="app.observability.slow_query"):
        slow.log(sql, duration_ms=1.5, rows=3)
    record = caplog.records[-1]
    assert record.event == "slow_query"
    assert record.duration_ms == 1.5
    assert record.query_hash == hashlib.sha1(sql[:200].encode("utf-8")).hexdigest()
    assert record.rows == 3


def test_slow_query_ignores_fast(caplog) -> None:
    slow = SlowQueryLogger(threshold_ms=200)
    with caplog.at_level(logging.WARNING, logger="app.observability.slow_query"):
        slow.log("SELECT 1", duration_ms=5, rows=1)
    assert not [r for r in caplog.records if getattr(r, "event", None) == "slow_query"]


async def test_slow_query_measure_async(caplog) -> None:
    slow = SlowQueryLogger(threshold_ms=0)

    async def query(a: int, b: int) -> list[int]:
        return [a, b, a + b]

    with caplog.at_level(logging.WARNING, logger="app.observability.slow_query"):
        result = await slow.measure("SELECT a, b FROM t", query, 1, 2)
    assert result == [1, 2, 3]
    record = caplog.records[-1]
    assert record.event == "slow_query"
    assert record.rows == 3
