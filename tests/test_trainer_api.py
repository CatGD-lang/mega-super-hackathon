"""API тренажёра через TestClient (сервер не запускается)."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="зависимости тренажёра: trainer/requirements.txt")
pytest.importorskip("httpx", reason="TestClient требует httpx: trainer/requirements.txt")

from fastapi.testclient import TestClient  # noqa: E402

from trainer.app import EXERCISES_PATH, create_app, load_document  # noqa: E402


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture(scope="module")
def document() -> dict:
    return load_document(EXERCISES_PATH)


def test_health(client, document) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "exercises": len(document["exercises"])}


def test_levels_with_counts(client, document) -> None:
    data = client.get("/api/levels").json()
    assert [level["id"] for level in data["levels"]] == ["obvious", "obfuscated", "borderline"]
    assert sum(level["count"] for level in data["levels"]) == data["total"]
    assert data["total"] == len(document["exercises"]) >= 40
    assert all(level["title"] and level["description"] for level in data["levels"])


@pytest.mark.parametrize("level", ["obvious", "obfuscated", "borderline"])
def test_exercises_by_level(client, level) -> None:
    data = client.get("/api/exercises", params={"level": level}).json()
    assert data["level"] == level
    assert data["exercises"]
    for exercise in data["exercises"]:
        assert exercise["level"] == level
        assert exercise["answer"] in {option["id"] for option in exercise["options"]}
        assert exercise["explanation"]


def test_all_exercises_by_default(client, document) -> None:
    for query in ({}, {"level": "all"}):
        data = client.get("/api/exercises", params=query).json()
        assert len(data["exercises"]) == len(document["exercises"])


def test_unknown_level_is_404(client) -> None:
    response = client.get("/api/exercises", params={"level": "nightmare"})
    assert response.status_code == 404


def test_static_index_is_served(client) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Факт или фейк" in response.text
    for asset, kind in (("/style.css", "text/css"), ("/app.js", "javascript")):
        asset_response = client.get(asset)
        assert asset_response.status_code == 200
        assert kind in asset_response.headers["content-type"]


def test_api_has_priority_over_static(client) -> None:
    assert client.get("/api/health").headers["content-type"].startswith("application/json")
    assert client.get("/missing.html").status_code == 404


def test_no_write_methods(client) -> None:
    assert client.post("/api/exercises").status_code == 405
