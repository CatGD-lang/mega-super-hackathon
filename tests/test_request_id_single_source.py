"""Единый владелец request-id: ``app.observability.context``.

Проверяем, что в ``web/middleware/request_id.py`` больше нет второго
``ContextVar``: контекст, логи, ``request.state`` и заголовок ответа видят
одно и то же значение, а вложенные/соседние запросы не «залипают».
"""

from __future__ import annotations

import io
import json
import logging
from typing import Any

import pytest

pytest.importorskip("fastapi", reason="request-id проверяется через FastAPI")
pytest.importorskip("httpx", reason="TestClient требует httpx")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.observability import context as ctx  # noqa: E402
from app.observability.logging import JsonFormatter  # noqa: E402
from web.middleware import request_id as web_request_id  # noqa: E402

_LOGGER_NAME = "test.request_id.single_source"


# --- Один источник -----------------------------------------------------------


def test_web_module_is_pure_reexport() -> None:
    """Все имена — те же объекты, что в ``app.observability.context``."""
    assert web_request_id.request_id_var is ctx.request_id_var
    assert web_request_id.current_request_id is ctx.current_request_id
    assert web_request_id.new_request_id is ctx.new_request_id
    assert web_request_id.set_request_id is ctx.set_request_id
    assert web_request_id.reset_request_id is ctx.reset_request_id
    assert web_request_id.RequestIdMiddleware is ctx.RequestIdMiddleware
    assert web_request_id.REQUEST_ID_HEADER == ctx.REQUEST_ID_HEADER == "x-request-id"
    # Прежний приватный contextvar в веб-модуле удалён.
    assert not hasattr(web_request_id, "_REQUEST_ID")


def test_set_and_reset_roundtrip() -> None:
    """set/reset работают через любой из модулей — значение общее."""
    assert ctx.current_request_id() is None
    token = web_request_id.set_request_id("req-manual")
    try:
        assert ctx.current_request_id() == "req-manual"
        assert web_request_id.current_request_id() == "req-manual"
    finally:
        web_request_id.reset_request_id(token)
    assert ctx.current_request_id() is None


# --- Middleware --------------------------------------------------------------


def _build_app(captured: list[dict[str, Any]], stream: io.StringIO) -> FastAPI:
    """Мини-приложение: отдаёт id из контекста/state и пишет JSON-лог."""
    logger = logging.getLogger(_LOGGER_NAME)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    app = FastAPI()

    @app.get("/id")
    async def echo_id(request: Request) -> dict[str, Any]:
        logger.info("in-handler")
        captured.append(json.loads(stream.getvalue().strip().splitlines()[-1]))
        return {
            "context": ctx.current_request_id(),
            "state": request.state.request_id,
        }

    app.add_middleware(web_request_id.RequestIdMiddleware)
    return app


def test_middleware_shares_id_between_context_state_logs_and_header() -> None:
    """Один и тот же id: контекст, state, JSON-лог и ``X-Request-ID``."""
    captured: list[dict[str, Any]] = []
    stream = io.StringIO()
    client = TestClient(_build_app(captured, stream))

    response = client.get("/id", headers={"X-Request-ID": "abc-123"})

    assert response.status_code == 200
    body = response.json()
    assert body == {"context": "abc-123", "state": "abc-123"}
    assert response.headers["x-request-id"] == "abc-123"
    assert captured and captured[0]["request_id"] == "abc-123"


def test_middleware_generates_hex_id_when_header_absent() -> None:
    """Без входного заголовка id генерируется и совпадает везде."""
    captured: list[dict[str, Any]] = []
    client = TestClient(_build_app(captured, io.StringIO()))

    response = client.get("/id")
    request_id = response.json()["context"]

    assert isinstance(request_id, str) and len(request_id) == 32
    assert all(ch in "0123456789abcdef" for ch in request_id)
    assert response.headers["x-request-id"] == request_id
    assert captured and captured[0]["request_id"] == request_id


# --- Вложенность и восстановление контекста ----------------------------------


async def _run_request(
    incoming: str | None,
    *,
    inner: Any = None,
    observed: dict[str, Any] | None = None,
    fail: bool = False,
) -> None:
    """Прогнать один HTTP-запрос через middleware напрямую (без TestClient)."""
    observed = observed if observed is not None else {}

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        observed["context"] = ctx.current_request_id()
        observed["state"] = scope["state"]["request_id"]
        if inner is not None:
            await inner()
            observed["after_inner"] = ctx.current_request_id()
        if fail:
            raise RuntimeError("обработчик упал")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    async def send(_message: dict[str, Any]) -> None:
        return None

    headers = [] if incoming is None else [(b"x-request-id", incoming.encode("latin-1"))]
    scope = {"type": "http", "headers": headers}
    await web_request_id.RequestIdMiddleware(app)(scope, receive, send)


async def test_nested_request_restores_outer_id() -> None:
    """Вложенный запрос не перетирает id внешнего и не залипает после него."""
    outer: dict[str, Any] = {}
    inner: dict[str, Any] = {}

    async def nested() -> None:
        await _run_request("inner-id", observed=inner)

    await _run_request("outer-id", inner=nested, observed=outer)

    assert outer["context"] == outer["state"] == "outer-id"
    assert outer["after_inner"] == "outer-id"
    assert inner["context"] == inner["state"] == "inner-id"
    assert ctx.current_request_id() is None


async def test_sequential_requests_do_not_leak() -> None:
    """Каждый запрос видит свой id; после — контекст пуст."""
    for incoming in ("first", "second", "third"):
        observed: dict[str, Any] = {}
        await _run_request(incoming, observed=observed)
        assert observed["context"] == observed["state"] == incoming
        assert ctx.current_request_id() is None


async def test_context_reset_even_when_handler_raises() -> None:
    """Исключение в приложении не оставляет id в контексте."""
    observed: dict[str, Any] = {}
    with pytest.raises(RuntimeError):
        await _run_request("boom-id", observed=observed, fail=True)

    assert observed["context"] == "boom-id"
    assert ctx.current_request_id() is None
