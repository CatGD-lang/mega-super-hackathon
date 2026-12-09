"""Адаптер внешней модели (тема №2): HTTP POST {text} -> {label, score, categories[]}.

Детектор не зависит от правил `rules.json`: он включается только при
заданном URL (`CLASSIFIER_URL`). Любая ошибка сети, таймаут или мусор в ответе
дают пустой список находок: модель лишь дополняет правила и не должна ронять
конвейер. После `failure_threshold` подряд ошибок срабатывает простой circuit
breaker: `cooldown` секунд запросы не отправляются вообще.

Находки модели получают action_hint=REVIEW и потолок score ниже порога блока,
поэтому одна модель без правил сама ничего не банит.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.analysis.base import (
    ActionHint,
    AnalysisInput,
    Category,
    Finding,
    Severity,
)

logger = logging.getLogger(__name__)

ENV_URL = "CLASSIFIER_URL"
ENV_TIMEOUT = "CLASSIFIER_TIMEOUT"

DEFAULT_TIMEOUT = 1.5  # секунды
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN = 30.0  # секунды
DEFAULT_MIN_SCORE = 0.5  # доля 0..1
DEFAULT_MAX_FINDING_SCORE = 69  # ниже порога блока (70)
MAX_TEXT_LEN = 4000

CLEAN_LABELS = frozenset({"ok", "clean", "safe", "normal", "allow", "none", "neutral"})

# transport(url, body, timeout) -> тело ответа; бросает исключение при сбое.
Transport = Callable[[str, bytes, float], bytes]


def urllib_transport(url: str, body: bytes, timeout: float) -> bytes:
    """Блокирующий POST через stdlib (детектор уже запускается в to_thread)."""
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("classifier: поддерживаются только http(s) URL")
    request = urllib.request.Request(  # noqa: S310 - схема проверена выше
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return response.read()


@dataclass(frozen=True, slots=True)
class ClassifierSettings:
    url: str | None = None
    timeout: float = DEFAULT_TIMEOUT

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ClassifierSettings:
        source = os.environ if env is None else env
        url = (source.get(ENV_URL) or "").strip() or None
        try:
            timeout = float(source.get(ENV_TIMEOUT) or DEFAULT_TIMEOUT)
        except ValueError:
            timeout = DEFAULT_TIMEOUT
        if timeout <= 0:
            timeout = DEFAULT_TIMEOUT
        return cls(url=url, timeout=timeout)


class ClassifierDetector:
    name = "classifier"

    def __init__(
        self,
        url: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown: float = DEFAULT_COOLDOWN,
        min_score: float = DEFAULT_MIN_SCORE,
        max_finding_score: int = DEFAULT_MAX_FINDING_SCORE,
        transport: Transport = urllib_transport,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = (url or "").strip() or None
        self.timeout = timeout
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown = cooldown
        self.min_score = min_score
        self.max_finding_score = max_finding_score
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0

    @property
    def enabled(self) -> bool:
        return self.url is not None

    @property
    def circuit_open(self) -> bool:
        with self._lock:
            return self._clock() < self._open_until

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        if not self.enabled or not content.text.strip():
            return ()
        if self.circuit_open:
            return ()
        try:
            payload = self._request(content.text)
            findings = self._to_findings(payload)
        except Exception as exc:
            self._record_failure(exc)
            return ()
        self._record_success()
        return findings

    def _request(self, text: str) -> Mapping[str, Any]:
        assert self.url is not None
        body = json.dumps({"text": text[:MAX_TEXT_LEN]}, ensure_ascii=False).encode("utf-8")
        raw = self._transport(self.url, body, self.timeout)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("classifier: ответ не JSON-объект")
        return payload

    def _record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0

    def _record_failure(self, exc: Exception) -> None:
        with self._lock:
            self._failures += 1
            tripped = self._failures >= self.failure_threshold
            if tripped:
                self._open_until = self._clock() + self.cooldown
                self._failures = 0
        logger.warning("classifier: сбой (%s: %s)", type(exc).__name__, exc)
        if tripped:
            logger.warning("classifier: breaker открыт на %.1f c", self.cooldown)

    def _to_findings(self, payload: Mapping[str, Any]) -> tuple[Finding, ...]:
        label = str(payload.get("label", "")).strip().lower()
        if not label:
            raise ValueError("classifier: в ответе нет label")
        score = float(payload["score"])  # KeyError/ValueError -> сбой
        if not 0.0 <= score <= 1.0:
            raise ValueError(f"classifier: score вне 0..1: {score}")

        if label in CLEAN_LABELS or score < self.min_score:
            return ()

        raw_categories = payload.get("categories") or []
        if not isinstance(raw_categories, list):
            raise ValueError("classifier: categories должен быть списком")

        categories: list[Category] = []
        for item in raw_categories:
            try:
                category = Category(str(item).strip().upper())
            except ValueError:
                category = Category.SUSPICIOUS
            if category not in categories:
                categories.append(category)
        if not categories:
            categories.append(Category.SUSPICIOUS)

        points = min(self.max_finding_score, round(score * 100))
        severity = Severity.from_score(points)
        evidence = f"label={label} score={score:.2f}"
        return tuple(
            Finding(
                rule_id=f"classifier_{category.value.lower()}",
                title=f"Модель: {category.value}",
                category=category,
                severity=severity,
                score=points,
                action_hint=ActionHint.REVIEW,
                detector=self.name,
                explain="Внешняя модель оценила сообщение как нарушение.",
                evidence=evidence,
            )
            for category in categories
        )
