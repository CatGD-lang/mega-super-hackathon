"""Адаптер внешней модели (тема №2): HTTP POST {text} -> {label, score, categories[]}.

Детектор не зависит от правил `rules.json`: он включается только при
заданном URL (`CLASSIFIER_URL`). Любая ошибка сети, таймаут или мусор в ответе
дают пустой список находок: модель лишь дополняет правила и не должна ронять
конвейер. После `failure_threshold` подряд ошибок срабатывает простой circuit
breaker: `cooldown` секунд запросы не отправляются вообще, затем идёт один
пробный запрос (его сбой снова открывает breaker сразу; пока он в полёте,
остальные сообщения идут без модели).

Детектор работает в общем пуле потоков вместе с regex-детекторами, поэтому
одновременно в полёте не больше `max_in_flight` запросов: зависший сервис
не может занять пул и оставить сообщения без проверки правилами.

Для гибридного скора (`app/analysis/hybrid.py`) детектор отдаёт сырую оценку
модели через `assess()`: `None` означает «модель не ответила».

Находки модели получают action_hint=REVIEW и потолок score ниже порога блока,
поэтому одна модель без правил сама ничего не банит.
"""

from __future__ import annotations

import json
import logging
import math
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
ENV_FAILURES = "CLASSIFIER_FAILURES"
ENV_COOLDOWN = "CLASSIFIER_COOLDOWN"
ENV_W_REGEX = "CLASSIFIER_W_REGEX"
ENV_W_MODEL = "CLASSIFIER_W_MODEL"

# Не больше таймаута детектора в менеджере (0.5 c): дольше менеджер всё равно не ждёт.
DEFAULT_TIMEOUT = 0.5  # секунды
DEFAULT_MAX_IN_FLIGHT = 2
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_COOLDOWN = 30.0  # секунды
DEFAULT_W_REGEX = 0.6
DEFAULT_W_MODEL = 0.4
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


def _env_float(source: Mapping[str, str], key: str, default: float, *, minimum: float) -> float:
    """Число из окружения; мусор и значения ниже `minimum` дают `default`."""
    try:
        value = float(source.get(key) or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= minimum else default


@dataclass(frozen=True, slots=True)
class ClassifierSettings:
    url: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    failure_threshold: int = DEFAULT_FAILURE_THRESHOLD
    cooldown: float = DEFAULT_COOLDOWN
    w_regex: float = DEFAULT_W_REGEX
    w_model: float = DEFAULT_W_MODEL

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ClassifierSettings:
        source = os.environ if env is None else env
        url = (source.get(ENV_URL) or "").strip() or None
        timeout = _env_float(source, ENV_TIMEOUT, DEFAULT_TIMEOUT, minimum=0.0)
        if timeout <= 0:
            timeout = DEFAULT_TIMEOUT
        failures = int(_env_float(source, ENV_FAILURES, DEFAULT_FAILURE_THRESHOLD, minimum=1.0))
        cooldown = _env_float(source, ENV_COOLDOWN, DEFAULT_COOLDOWN, minimum=0.0)
        w_regex = _env_float(source, ENV_W_REGEX, DEFAULT_W_REGEX, minimum=0.0)
        w_model = _env_float(source, ENV_W_MODEL, DEFAULT_W_MODEL, minimum=0.0)
        if w_regex + w_model <= 0:
            w_regex, w_model = DEFAULT_W_REGEX, DEFAULT_W_MODEL
        return cls(
            url=url,
            timeout=timeout,
            failure_threshold=failures,
            cooldown=cooldown,
            w_regex=w_regex,
            w_model=w_model,
        )


@dataclass(frozen=True, slots=True)
class ModelAssessment:
    """Разобранный ответ модели. `risk` - доля 0..1 (0 для «чистых» меток)."""

    label: str
    score: float
    risk: float
    flagged: bool
    categories: tuple[Category, ...] = ()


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
        w_regex: float = DEFAULT_W_REGEX,
        w_model: float = DEFAULT_W_MODEL,
        transport: Transport = urllib_transport,
        clock: Callable[[], float] = time.monotonic,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
    ) -> None:
        self.url = (url or "").strip() or None
        self.timeout = timeout
        self.max_in_flight = max(1, max_in_flight)
        self._in_flight = 0
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown = cooldown
        self.min_score = min_score
        self.max_finding_score = max_finding_score
        self.w_regex = w_regex
        self.w_model = w_model
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._probing = False  # breaker сработал, ждём итог пробного запроса

    @property
    def enabled(self) -> bool:
        return self.url is not None

    @property
    def circuit_open(self) -> bool:
        with self._lock:
            return self._clock() < self._open_until

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        assessment = self.assess(content)
        if assessment is None or not assessment.flagged:
            return ()
        return self._to_findings(assessment)

    def assess(self, content: AnalysisInput) -> ModelAssessment | None:
        """Оценка модели или `None`, если она не ответила (выключена, breaker, сбой)."""
        if not self.enabled or not content.text.strip():
            return None
        if not self._acquire():
            return None
        try:
            assessment = self._parse(self._request(content.text))
        except Exception as exc:
            self._record_failure(exc)
            return None
        self._record_success()
        return assessment

    def _request(self, text: str) -> Mapping[str, Any]:
        assert self.url is not None
        body = json.dumps({"text": text[:MAX_TEXT_LEN]}, ensure_ascii=False).encode("utf-8")
        raw = self._transport(self.url, body, self.timeout)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("classifier: ответ не JSON-объект")
        return payload

    def _acquire(self) -> bool:
        """Слот на запрос: breaker закрыт, пробный запрос не в полёте, лимит не исчерпан."""
        with self._lock:
            if self._clock() < self._open_until:
                return False
            if (self._probing and self._in_flight) or self._in_flight >= self.max_in_flight:
                return False
            self._in_flight += 1
            return True

    def _record_success(self) -> None:
        with self._lock:
            self._in_flight -= 1
            self._failures = 0
            self._open_until = 0.0
            self._probing = False

    def _record_failure(self, exc: Exception) -> None:
        with self._lock:
            self._in_flight -= 1
            self._failures += 1
            # Сбой пробного запроса после cooldown открывает breaker сразу.
            tripped = self._probing or self._failures >= self.failure_threshold
            if tripped:
                self._open_until = self._clock() + self.cooldown
                self._failures = 0
                self._probing = True
        logger.warning("classifier: сбой (%s: %s)", type(exc).__name__, exc)
        if tripped:
            logger.warning("classifier: breaker открыт на %.1f c", self.cooldown)

    def _parse(self, payload: Mapping[str, Any]) -> ModelAssessment:
        label = str(payload.get("label", "")).strip().lower()
        if not label:
            raise ValueError("classifier: в ответе нет label")
        score = float(payload["score"])  # KeyError/ValueError -> сбой
        if not 0.0 <= score <= 1.0:
            raise ValueError(f"classifier: score вне 0..1: {score}")

        clean = label in CLEAN_LABELS
        if clean or score < self.min_score:
            return ModelAssessment(label, score, 0.0 if clean else score, False)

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
        return ModelAssessment(label, score, score, True, tuple(categories))

    def _to_findings(self, assessment: ModelAssessment) -> tuple[Finding, ...]:
        points = min(self.max_finding_score, round(assessment.score * 100))
        return model_findings(assessment, points, self.name)


def model_findings(assessment: ModelAssessment, points: int, detector: str) -> tuple[Finding, ...]:
    """Находки по категориям модели с заданным score (для detect и гибрида)."""
    severity = Severity.from_score(points)
    evidence = f"label={assessment.label} score={assessment.score:.2f}"
    return tuple(
        Finding(
            rule_id=f"classifier_{category.value.lower()}",
            title=f"Модель: {category.value}",
            category=category,
            severity=severity,
            score=points,
            action_hint=ActionHint.REVIEW,
            detector=detector,
            explain="Внешняя модель оценила сообщение как нарушение.",
            evidence=evidence,
        )
        for category in assessment.categories
    )
