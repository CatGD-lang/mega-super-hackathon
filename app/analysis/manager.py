"""Менеджер анализа: параллельный запуск детекторов, агрегация, пороги.

Порядок работы:
1. Нормализация текста (один раз).
2. Извлечение ссылок (один раз).
3. Параллельный запуск детекторов с таймаутом.
4. Агрегация findings -> Verdict через aggregate().
5. Возврат Verdict с итоговым score, действием и списком сработавших правил.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.analysis.base import (
    AnalysisInput,
    Finding,
    Verdict,
    VerdictAction,
    aggregate,
)
from app.analysis.detectors.classifier import (
    ClassifierDetector,
    ClassifierSettings,
    ModelAssessment,
)
from app.analysis.hybrid import blend_findings
from app.analysis.links import LinkExtraction, extract_links
from app.analysis.normalize import normalize_text
from app.analysis.registry import build_detectors
from app.analysis.rules import Ruleset

if TYPE_CHECKING:
    from app.analysis.base import Detector

logger = logging.getLogger(__name__)

DEFAULT_DETECTOR_TIMEOUT = 0.5  # секунды
DEFAULT_TOTAL_TIMEOUT = 1.5  # секунды


@dataclass(frozen=True, slots=True)
class AnalysisContext:
    """Контекст анализа: исходные данные + предвычисленные поля."""

    text: str
    urls: tuple[str, ...] = ()
    forwarded: dict | None = None
    entities: tuple[dict, ...] = ()
    forward_from: str | None = None
    author_name: str | None = None
    author_username: str | None = None

    normalized: str = ""
    links: LinkExtraction | None = None

    def to_input(self) -> AnalysisInput:
        return AnalysisInput(
            text=self.text,
            normalized=self.normalized,
            urls=self.urls,
            forwarded=self.forwarded,
            links=self.links,
            entities=self.entities,
            forward_from=self.forward_from,
            author_name=self.author_name,
            author_username=self.author_username,
        )


class AnalysisManager:
    """Координирует детекторы и собирает вердикт."""

    def __init__(
        self,
        ruleset: Ruleset,
        *,
        detector_timeout: float = DEFAULT_DETECTOR_TIMEOUT,
        total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
        only_detectors: Sequence[str] | None = None,
        mvp_only: bool = True,
        enabled_only: bool = True,
        classifier: ClassifierSettings | None = None,
    ) -> None:
        self.ruleset = ruleset
        self.detector_timeout = detector_timeout
        self.total_timeout = total_timeout
        self.detectors = build_detectors(
            ruleset,
            only=only_detectors,
            mvp_only=mvp_only,
            enabled_only=enabled_only,
            classifier=classifier,
        )

    @property
    def model(self) -> ClassifierDetector | None:
        """Модель, участвующая в гибридном скоре (если подключена)."""
        for detector in self.detectors:
            if isinstance(detector, ClassifierDetector):
                return detector
        return None

    async def _run_model(
        self, model: ClassifierDetector, content: AnalysisInput
    ) -> ModelAssessment | None:
        """Оценка модели; любой сбой или таймаут означает «модель не ответила»."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(model.assess, content),
                timeout=self.detector_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("модель не уложилась в %.3f c, гибрид отключён", self.detector_timeout)
        except Exception:
            logger.exception("модель завершилась ошибкой, гибрид отключён")
        return None

    async def _run_detector(self, detector: Detector, content: AnalysisInput) -> Sequence[Finding]:
        """Запустить один детектор с таймаутом."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(detector.detect, content),
                timeout=self.detector_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "детектор %s не уложился в %.3f c",
                detector.name,
                self.detector_timeout,
            )
            return ()
        except Exception:
            # Ошибка одного детектора не должна ронять весь конвейер.
            logger.exception("детектор %s завершился ошибкой", detector.name)
            return ()

    async def analyze(self, context: AnalysisContext) -> Verdict:
        """Полный цикл: нормализация -> извлечение -> детекторы -> агрегация."""
        start = time.monotonic()

        # 1. Нормализация текста: готовый результат важнее повторного расчёта.
        normalized = context.normalized or normalize_text(context.text)

        # 2. Извлечение ссылок: используем готовое, если его передали.
        links = (
            context.links
            if context.links is not None
            else extract_links(context.text, context.urls)
        )

        # Обновляем контекст
        prepared = AnalysisContext(
            text=context.text,
            urls=context.urls,
            forwarded=context.forwarded,
            entities=context.entities,
            forward_from=context.forward_from,
            author_name=context.author_name,
            author_username=context.author_username,
            normalized=normalized,
            links=links,
        )
        content = prepared.to_input()

        # 3. Параллельный запуск детекторов
        model = self.model
        regex_detectors = [d for d in self.detectors if d is not model]
        try:
            *results, assessment = await asyncio.wait_for(
                asyncio.gather(
                    *(self._run_detector(d, content) for d in regex_detectors),
                    self._run_model(model, content) if model else _no_model(),
                ),
                timeout=self.total_timeout,
            )
        except asyncio.TimeoutError:
            logger.error(
                "анализ превысил общий таймаут %.3f c, сообщение уходит на ручную проверку",
                self.total_timeout,
            )
            # Fail-closed, но без наказания: раньше здесь возвращался ALLOW,
            # и при медленной модели любое сообщение (даже с force_action:
            # block) проходило как чистое.
            return Verdict(
                score=0,
                action=VerdictAction.REVIEW,
                findings=(),
                categories=(),
                degraded=True,
            )

        # 4. Сбор всех findings
        all_findings: list[Finding] = []
        for findings in results:
            all_findings.extend(findings)

        # 4a. Гибридный скор: только если модель ответила, иначе чистый regex.
        if model is not None:
            all_findings = list(
                blend_findings(
                    all_findings,
                    assessment,
                    w_regex=model.w_regex,
                    w_model=model.w_model,
                    max_model_only_score=model.max_finding_score,
                )
            )

        # 5. Агрегация с порогами из ruleset
        verdict = aggregate(
            all_findings,
            review_threshold=self.ruleset.thresholds.review,
            block_threshold=self.ruleset.thresholds.block,
            max_score=self.ruleset.thresholds.max_score,
        )

        elapsed = time.monotonic() - start
        logger.debug(
            "анализ занял %.3f c: findings=%d, action=%s",
            elapsed,
            len(all_findings),
            verdict.action.value,
        )
        return verdict


async def _no_model() -> None:
    return None


def create_manager(
    ruleset: Ruleset,
    *,
    detector_timeout: float = DEFAULT_DETECTOR_TIMEOUT,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
    only_detectors: Sequence[str] | None = None,
    mvp_only: bool = True,
    enabled_only: bool = True,
    classifier: ClassifierSettings | None = None,
) -> AnalysisManager:
    """Фабрика для создания менеджера (удобно для тестов и DI)."""
    return AnalysisManager(
        ruleset,
        detector_timeout=detector_timeout,
        total_timeout=total_timeout,
        only_detectors=only_detectors,
        mvp_only=mvp_only,
        enabled_only=enabled_only,
        classifier=classifier,
    )
