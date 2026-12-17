"""Тесты middleware (request-id, ETag, gzip), схем и курсоров веб-API.

Приложение собирается прямо в тесте (``web/app.py`` — hot-файл, не трогаем).
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
pytest.importorskip("httpx", reason="TestClient требует httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import cursor as cursor_mod  # noqa: E402
from app.db.cursor import (  # noqa: E402
    decode_after,
    decode_cursor,
    encode_after,
    encode_cursor,
)
from app.db.repositories import Repositories  # noqa: E402
from web import db_api  # noqa: E402
from web.middleware import install  # noqa: E402
from web.middleware.request_id import current_request_id  # noqa: E402
from web.schemas import ChatOut, HealthOut, Page, ProblemDetail  # noqa: E402

CHAT_ID = -1001234567890
BIG_PAYLOAD = "x" * 2000  # заведомо больше порога gzip (500 байт)


def build_app() -> FastAPI:
    """Маленькое FastAPI-приложение только для проверки middleware."""
    app = FastAPI()

    @app.get("/id")
    async def echo_id() -> dict[str, str]:
        return {"request_id": current_request_id()}

    @app.get("/text")
    async def text() -> dict[str, str]:
        return {"message": "привет"}

    @app.get("/big")
    async def big() -> dict[str, str]:
        return {"payload": BIG_PAYLOAD}

    install(app)
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(build_app())


# --- request-id -----------------------------------------------------------


def test_request_id_generated_when_absent(client) -> None:
    response = client.get("/id")
    assert response.status_code == 200
    request_id = response.json()["request_id"]
    assert isinstance(request_id, str)
    assert len(request_id) == 32
    assert all(ch in "0123456789abcdef" for ch in request_id)
    # Эхо в заголовке ответа совпадает с id запроса.
    assert response.headers["x-request-id"] == request_id


def test_request_id_echoes_incoming(client) -> None:
    response = client.get("/id", headers={"X-Request-ID": "abc-123"})
    assert response.json()["request_id"] == "abc-123"
    assert response.headers["x-request-id"] == "abc-123"


# --- ETag -----------------------------------------------------------------


def test_etag_200_then_304(client) -> None:
    first = client.get("/text")
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert etag.startswith('W/"') and etag.endswith('"')

    second = client.get("/text", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""
    # ETag присутствует и на 304 — клиент может продолжать кэш.
    assert second.headers.get("etag") == etag


def test_etag_absent_on_other_etag(client) -> None:
    first = client.get("/text")
    assert first.status_code == 200
    other = client.get("/text", headers={"If-None-Match": 'W/"deadbeef"'})
    assert other.status_code == 200


# --- gzip -----------------------------------------------------------------


def test_gzip_compresses_large_response(client) -> None:
    response = client.get("/big", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    # httpx прозрачно распаковывает тело.
    assert response.json()["payload"] == BIG_PAYLOAD


def test_gzip_skips_small_response(client) -> None:
    response = client.get("/text", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert "content-encoding" not in response.headers


# --- cursor ---------------------------------------------------------------


def test_cursor_roundtrip() -> None:
    data = {"chat_id": CHAT_ID, "created_at": 1700000000, "id": 42}
    raw = encode_cursor(data)
    assert isinstance(raw, str) and raw
    assert decode_cursor(raw) == data


def test_cursor_unicode_roundtrip() -> None:
    data = {"title": "Phylax Chat Manager 🛡", "name": "Иван"}
    assert decode_cursor(encode_cursor(data)) == data


def test_cursor_garbage_is_none() -> None:
    assert decode_cursor("garbage") is None
    assert decode_cursor("!!! not base64 !!!") is None
    assert decode_cursor("") is None
    assert decode_cursor(None) is None


def test_cursor_long_payload() -> None:
    data = {"k": list(range(1000))}
    raw = encode_cursor(data)
    assert decode_cursor(raw) == data
    # Очень длинная мусорная строка не бросает, а даёт None.
    assert decode_cursor("A" * 20000) is None


def test_after_helpers() -> None:
    values = (1700000000, 42)
    raw = encode_after(values)
    assert decode_after(raw) == list(values)
    assert decode_after("garbage") is None
    assert decode_after(encode_cursor({"other": 1})) is None


def test_cursor_json_is_compact_and_sorted() -> None:
    raw = encode_cursor({"b": 1, "a": 2})
    # base64url без паддинга.
    assert "=" not in raw
    assert decode_cursor(raw) == {"a": 2, "b": 1}


# --- схемы ----------------------------------------------------------------


async def test_page_chatout_validates_real_chat(db) -> None:
    """``Page[ChatOut]`` валидирует реальный элемент ``db_api.list_chats``."""
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Студенты · чат")
    await repos.filters.upsert(CHAT_ID, "keywords", weight=1.2, threshold=40)
    await db.commit()

    items = await db_api.list_chats(db)
    assert items, "список чатов не должен быть пустым"

    page = Page[ChatOut].model_validate({"items": items, "next_cursor": None, "total": len(items)})
    assert page.total == len(items)
    assert page.next_cursor is None
    chat = page.items[0]
    assert chat.chat_id == CHAT_ID
    assert chat.title == "Студенты · чат"
    assert chat.enabled is True
    assert chat.events_total == 0


async def test_healthout_validates_real_health(db) -> None:
    data = await db_api.get_health(db)
    data["database"] = "data/bot.db"  # добавляет web/app.py
    model = HealthOut.model_validate(data)
    assert model.status == "ok"
    assert "events" in model.tables


def test_problem_detail_defaults() -> None:
    problem = ProblemDetail(status=404, title="не найдено", detail="чат отсутствует")
    assert problem.type == "about:blank"
    assert problem.status == 404


def test_cursor_module_has_all() -> None:
    for name in ("encode_cursor", "decode_cursor", "encode_after", "decode_after"):
        assert hasattr(cursor_mod, name)
