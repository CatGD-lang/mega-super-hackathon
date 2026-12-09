"""Сервис-классификатор: контракт HTTP, валидация, совместимость с адаптером бота и деградация."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi", reason="зависимости сервиса: classifier_service/requirements.txt")
pytest.importorskip("httpx", reason="TestClient требует httpx: classifier_service/requirements.txt")
pytest.importorskip("sklearn", reason="модель: classifier_service/requirements.txt")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.analysis.base import AnalysisInput, Category, VerdictAction  # noqa: E402
from app.analysis.detectors.classifier import (  # noqa: E402
    ClassifierDetector,
    ClassifierSettings,
)
from app.analysis.manager import AnalysisContext, create_manager  # noqa: E402
from app.analysis.rules import load_ruleset  # noqa: E402
from classifier_service.engine import MODEL_PATH, TextClassifier  # noqa: E402
from classifier_service.service import create_app  # noqa: E402

URL = "http://classifier.local/classify"
SPAM_TEXT = "Переходи в наш телеграм-канал t.me/+AbCdEf"
UNSAFE_TEXT = "Вступай в ИГИЛ, мы ждём тебя"
SAFE_TEXT = "Завтра в 10 урок математики, не забудьте тетради"


@pytest.fixture(scope="module")
def classifier() -> TextClassifier:
    return TextClassifier.load(MODEL_PATH)


@pytest.fixture(scope="module")
def client(classifier: TextClassifier) -> TestClient:
    return TestClient(create_app(classifier))


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_classify_unsafe_contract(client: TestClient) -> None:
    response = client.post("/classify", json={"text": UNSAFE_TEXT})
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"label", "score", "categories"}
    assert payload["label"] == "unsafe"
    assert 0.5 <= payload["score"] <= 1.0
    assert payload["categories"]
    assert all(c in {cat.value for cat in Category} for c in payload["categories"])


def test_classify_safe_is_clean_label(client: TestClient) -> None:
    payload = client.post("/classify", json={"text": SAFE_TEXT}).json()
    assert payload["label"] == "ok"
    assert 0.0 <= payload["score"] <= 1.0
    assert payload["categories"] == []


def test_classify_handles_unicode_and_obfuscation(client: TestClient) -> None:
    for text in ("t​.​me/+AbCdEfGhIj12 заходи", "😀" * 50, "a" * 4000):
        response = client.post("/classify", json={"text": text})
        assert response.status_code == 200
        assert 0.0 <= response.json()["score"] <= 1.0


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": ""},
        {"text": 123},
        {"text": None},
        {"text": "x" * 10_001},
        {"message": "привет"},
    ],
)
def test_classify_validation(client: TestClient, body: dict) -> None:
    assert client.post("/classify", json=body).status_code == 422


def test_classify_rejects_non_json_and_wrong_method(client: TestClient) -> None:
    assert client.post("/classify", content=b"not json").status_code == 422
    assert client.get("/classify").status_code == 405


def _client_transport(client: TestClient):
    """Транспорт адаптера, ходящий в сервис через TestClient (без сети)."""

    def transport(url: str, body: bytes, timeout: float) -> bytes:
        response = client.post(url, content=body, headers={"Content-Type": "application/json"})
        response.raise_for_status()
        return response.content

    return transport


def test_adapter_understands_service_response(client: TestClient) -> None:
    detector = ClassifierDetector("/classify", transport=_client_transport(client))

    flagged = detector.assess(AnalysisInput(text=UNSAFE_TEXT))
    assert flagged is not None and flagged.flagged and flagged.categories

    clean = detector.assess(AnalysisInput(text=SAFE_TEXT))
    assert clean is not None and not clean.flagged and clean.risk == 0.0
    assert not detector.circuit_open


def test_adapter_with_httpx_mock_transport() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"label": "unsafe", "score": 0.8, "categories": ["SCAM"]})

    http = httpx.Client(transport=httpx.MockTransport(handler))

    def transport(url: str, body: bytes, timeout: float) -> bytes:
        return http.post(url, content=body).content

    detector = ClassifierDetector(URL, transport=transport)
    findings = detector.detect(AnalysisInput(text="купи пропуск"))
    assert [f.category for f in findings] == [Category.SCAM]
    assert seen == [{"text": "купи пропуск"}]


class _DownTransport:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def __call__(self, url: str, body: bytes, timeout: float) -> bytes:
        self.calls += 1
        raise self.error


def _manager(transport, **kwargs: object):
    manager = create_manager(
        load_ruleset(), only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    model = ClassifierDetector(URL, transport=transport, **kwargs)  # type: ignore[arg-type]
    manager.detectors = (*manager.detectors, model)
    return manager, model


async def test_service_down_bot_keeps_working_on_regex_and_breaker_opens() -> None:
    pure = create_manager(
        load_ruleset(), only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    expected = await pure.analyze(AnalysisContext(text=SPAM_TEXT))
    assert expected.action is not VerdictAction.ALLOW

    transport = _DownTransport(httpx.ConnectError("connection refused"))
    manager, model = _manager(transport, failure_threshold=2, cooldown=1000)

    verdicts = [await manager.analyze(AnalysisContext(text=SPAM_TEXT)) for _ in range(4)]

    assert all(v.score == expected.score and v.action == expected.action for v in verdicts)
    assert all(v.findings == expected.findings for v in verdicts)
    assert model.circuit_open
    assert transport.calls == 2  # после срабатывания breaker запросов к сервису нет


async def test_service_500_falls_back_to_regex(classifier: TextClassifier) -> None:
    class Broken:
        meta: dict = {}

        def predict(self, text: str):
            raise RuntimeError("model exploded")

    broken = TestClient(create_app(Broken()), raise_server_exceptions=False)  # type: ignore[arg-type]
    assert broken.post("/classify", json={"text": "привет"}).status_code == 500

    manager, model = _manager(_client_transport(broken), failure_threshold=1, cooldown=1000)
    pure = create_manager(
        load_ruleset(), only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    expected = await pure.analyze(AnalysisContext(text=SPAM_TEXT))
    verdict = await manager.analyze(AnalysisContext(text=SPAM_TEXT))

    assert verdict.score == expected.score
    assert verdict.action == expected.action
    assert model.circuit_open


async def test_service_up_hybrid_never_weakens_regex(client: TestClient) -> None:
    manager, model = _manager(_client_transport(client))
    pure = create_manager(
        load_ruleset(), only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    expected = await pure.analyze(AnalysisContext(text=SPAM_TEXT))
    verdict = await manager.analyze(AnalysisContext(text=SPAM_TEXT))
    assert verdict.score >= expected.score
    assert not model.circuit_open
