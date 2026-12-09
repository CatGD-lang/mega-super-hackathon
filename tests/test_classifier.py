"""Адаптер внешней модели: успех, таймаут, ошибка, circuit breaker, отключён."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

from app.analysis.base import ActionHint, AnalysisInput, Category
from app.analysis.detectors.classifier import ClassifierDetector, ClassifierSettings
from app.analysis.registry import build_detectors
from app.analysis.rules import load_ruleset

URL = "http://model.local/classify"


class FakeTransport:
    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, float]] = []

    def __call__(self, url: str, body: bytes, timeout: float) -> bytes:
        self.calls.append((url, json.loads(body), timeout))
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, bytes) else json.dumps(item).encode()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(transport: FakeTransport, **kwargs: object) -> ClassifierDetector:
    return ClassifierDetector(URL, transport=transport, **kwargs)  # type: ignore[arg-type]


def content(text: str = "купи пропуск") -> AnalysisInput:
    return AnalysisInput(text=text)


def test_success_returns_findings() -> None:
    transport = FakeTransport({"label": "scam", "score": 0.9, "categories": ["SCAM", "spam"]})
    detector = make(transport, timeout=0.7)

    findings = detector.detect(content())

    assert {f.category for f in findings} == {Category.SCAM, Category.SPAM}
    assert all(f.detector == "classifier" and f.score == 69 for f in findings)
    assert all(f.action_hint is ActionHint.REVIEW for f in findings)
    assert transport.calls == [(URL, {"text": "купи пропуск"}, 0.7)]


def test_clean_label_and_low_score_give_nothing() -> None:
    clean = make(FakeTransport({"label": "ok", "score": 0.99, "categories": []}))
    low = make(FakeTransport({"label": "scam", "score": 0.2, "categories": ["SCAM"]}))
    assert clean.detect(content()) == ()
    assert low.detect(content()) == ()


def test_unknown_category_becomes_suspicious() -> None:
    detector = make(FakeTransport({"label": "bad", "score": 0.6, "categories": ["weird"]}))
    findings = detector.detect(content())
    assert [f.category for f in findings] == [Category.SUSPICIOUS]
    assert findings[0].score == 60


def test_timeout_falls_back_to_empty() -> None:
    detector = make(FakeTransport(TimeoutError("timed out")))
    assert detector.detect(content()) == ()


def test_error_and_garbage_fall_back_to_empty() -> None:
    for response in (
        ConnectionRefusedError("down"),
        b"<html>502</html>",
        b"[1, 2]",
        {"label": "scam"},
        {"label": "scam", "score": 7, "categories": []},
        {"label": "scam", "score": 0.9, "categories": "SCAM"},
    ):
        assert make(FakeTransport(response)).detect(content()) == ()


def test_breaker_opens_and_recovers() -> None:
    clock = Clock()
    transport = FakeTransport(
        OSError("down"),
        OSError("down"),
        {"label": "scam", "score": 0.9, "categories": ["SCAM"]},
    )
    detector = make(transport, failure_threshold=2, cooldown=10, clock=clock)

    assert detector.detect(content()) == ()
    assert not detector.circuit_open
    assert detector.detect(content()) == ()
    assert detector.circuit_open
    assert len(transport.calls) == 2

    # Пока breaker открыт, запросов нет.
    assert detector.detect(content()) == ()
    assert len(transport.calls) == 2

    clock.now += 11
    assert not detector.circuit_open
    assert detector.detect(content())
    assert len(transport.calls) == 3


def test_breaker_defaults_are_three_failures_and_30_seconds() -> None:
    clock = Clock()
    detector = ClassifierDetector(URL, transport=FakeTransport(OSError("down")), clock=clock)
    assert (detector.failure_threshold, detector.cooldown) == (3, 30.0)
    for _ in range(2):
        detector.detect(content())
    assert not detector.circuit_open
    detector.detect(content())
    assert detector.circuit_open
    clock.now += 29
    assert detector.circuit_open
    clock.now += 2
    assert not detector.circuit_open


def test_failed_probe_reopens_breaker_immediately() -> None:
    clock = Clock()
    transport = FakeTransport(OSError("down"))
    detector = make(transport, failure_threshold=3, cooldown=10, clock=clock)
    for _ in range(3):
        detector.detect(content())
    assert detector.circuit_open
    assert len(transport.calls) == 3

    clock.now += 11
    assert detector.detect(content()) == ()  # пробный запрос провалился
    assert len(transport.calls) == 4
    assert detector.circuit_open  # одного сбоя достаточно


def test_assess_distinguishes_no_answer_from_clean() -> None:
    clean = make(FakeTransport({"label": "ok", "score": 0.9, "categories": []}))
    result = clean.assess(content())
    assert result is not None and result.risk == 0.0 and not result.flagged
    assert make(FakeTransport(OSError("down"))).assess(content()) is None


def test_success_resets_failure_counter() -> None:
    transport = FakeTransport(
        OSError("down"),
        {"label": "ok", "score": 0.1, "categories": []},
        OSError("down"),
    )
    detector = make(transport, failure_threshold=2)
    for _ in range(3):
        detector.detect(content())
    assert not detector.circuit_open


def test_disabled_without_url_makes_no_requests() -> None:
    transport = FakeTransport({"label": "scam", "score": 0.9, "categories": ["SCAM"]})
    detector = ClassifierDetector(None, transport=transport)
    assert not detector.enabled
    assert detector.detect(content()) == ()
    assert transport.calls == []


def test_empty_text_skips_request() -> None:
    transport = FakeTransport({"label": "scam", "score": 0.9, "categories": []})
    assert make(transport).detect(content("   ")) == ()
    assert transport.calls == []


def test_settings_from_env() -> None:
    assert not ClassifierSettings.from_env({}).enabled
    settings = ClassifierSettings.from_env({"CLASSIFIER_URL": URL, "CLASSIFIER_TIMEOUT": "0.8"})
    assert settings.enabled and settings.timeout == 0.8
    broken = ClassifierSettings.from_env({"CLASSIFIER_URL": URL, "CLASSIFIER_TIMEOUT": "x"})
    assert broken.timeout == 0.5


def test_registry_adds_classifier_only_when_configured(monkeypatch) -> None:
    monkeypatch.delenv("CLASSIFIER_URL", raising=False)
    ruleset = load_ruleset()
    assert "classifier" not in {d.name for d in build_detectors(ruleset, only={"keywords"})}

    enabled = build_detectors(
        ruleset, only={"keywords", "classifier"}, classifier=ClassifierSettings(url=URL)
    )
    assert "classifier" in {d.name for d in enabled}

    excluded = build_detectors(ruleset, only={"keywords"}, classifier=ClassifierSettings(url=URL))
    assert "classifier" not in {d.name for d in excluded}


def test_in_flight_limit_skips_model_instead_of_queueing() -> None:
    # Зависший сервис занимает не больше max_in_flight потоков общего пула:
    # лишнее сообщение сразу идёт без модели - без запроса и без ожидания.
    entered, release = threading.Event(), threading.Event()
    calls: list[bytes] = []

    def hanging(url: str, body: bytes, timeout: float) -> bytes:
        calls.append(body)
        entered.set()
        release.wait(timeout=10)
        return json.dumps({"label": "scam", "score": 0.9, "categories": ["SCAM"]}).encode()

    detector = ClassifierDetector(URL, transport=hanging, max_in_flight=1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(detector.assess, content())
        try:
            assert entered.wait(timeout=10)
            assert detector.assess(content()) is None
            assert len(calls) == 1
        finally:
            release.set()
        assert first.result(timeout=10) is not None
    assert detector.assess(content()) is not None  # слот освободился
    assert len(calls) == 2
