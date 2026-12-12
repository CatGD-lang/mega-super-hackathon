"""Менеджер анализа: параллельный запуск детекторов, агрегация, пороги, LLM.

Порядок работы:
1. Нормализация текста (один раз).
2. Извлечение ссылок (один раз).
3. Параллельный запуск детекторов с таймаутом.
4. Агрегация findings -> Verdict через aggregate().
5. Если правила сомневаются (score в «неуверенной» зоне) и подключён
   LLM-роутер — эскалация в модель: её находки сливаются с правилами.
   Любой отказ модели (таймаут, битый JSON, исключение, исчерпанный
   бюджет) делает вердикт ``degraded`` и не ниже ``review`` — но никогда
   не поднимает исключение наружу.
6. Возврат Verdict с итоговым score, действием и списком сработавших правил.

Модель умеет только усиливать вердикт: ответ LLM «чисто» не понижает
находки правил, а ``no_punish`` (самоповреждение) сохраняется всегда.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.analysis.base import (
    MAX_SCORE,
    ActionHint,
    AnalysisInput,
    Category,
    Finding,
    Severity,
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
    from app.analysis.llm.router import LLMVerdict

logger = logging.getLogger(__name__)

DEFAULT_DETECTOR_TIMEOUT = 0.5  # секунды
# Общий бюджет анализа. 2.5 с — с запасом для Python-детекторов на медленном
# диске (прошлый 1.5 с ловил ложные таймауты при холодном импорте) и при этом
# заметно ниже лимита «сообщение не должно висеть» в 5 с.
DEFAULT_TOTAL_TIMEOUT = 2.5  # секунды

# Детектор, которым помечаются находки LLM-эскалации.
LLM_DETECTOR = "llm"
# Доля порога review, с которой правила считаются «неуверенными»: ниже неё
# сообщение чистое и модель не нужна.
DEFAULT_LLM_ESCALATE_RATIO = 0.5
# chat_id для вызовов без чата (/check из скрипта, ручные прогоны): роутеру
# нужен ключ для кеша/бюджета, а настоящего чата в контексте нет.
ANONYMOUS_CHAT_ID = 0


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
    # Чат нужен LLM-роутеру: кеш, бюджет и метрики считаются по чату.
    # Поле добавлено последним, все поля со значениями по умолчанию,
    # поэтому старые вызовы продолжают работать без изменений.
    chat_id: int | None = None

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


def llm_findings(verdict: Verdict) -> tuple[Finding, ...]:
    """Находки, которые пришли от LLM-эскалации (`detector == "llm"`)."""
    return tuple(finding for finding in verdict.findings if finding.detector == LLM_DETECTOR)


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
        llm_router: Any = None,
        llm_escalate_ratio: float = DEFAULT_LLM_ESCALATE_RATIO,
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
        # Роутер опционален: без него менеджер работает ровно как раньше.
        self.llm_router = llm_router
        self.llm_escalate_ratio = max(0.0, min(1.0, llm_escalate_ratio))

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

    async def _run_detector(
        self, detector: Detector, content: AnalysisInput
    ) -> Sequence[Finding] | None:
        """Запустить один детектор с таймаутом.

        ``None`` означает «ответа нет» (таймаут или исключение) — это отличается
        от пустого кортежа «проверил, нарушений нет», и анализ помечается
        ``degraded`` (fail-closed), иначе сообщение, которое ловит упавший
        детектор, прошло бы как чистое.
        """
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
            return None
        except Exception:
            # Ошибка одного детектора не должна ронять весь конвейер,
            # но и не должна выглядеть как «нарушений нет».
            logger.exception("детектор %s завершился ошибкой", detector.name)
            return None

    async def analyze(self, context: AnalysisContext) -> Verdict:
        """Полный цикл: нормализация -> извлечение -> детекторы -> агрегация -> LLM.

        Метод не бросает исключений: любой сбой превращается в вердикт
        ``degraded`` (не ниже ``review``), который уходит админам.
        """
        start = time.monotonic()
        # Общий бюджет анализа: детекторы и эскалация делят его между собой.
        deadline = start + self.total_timeout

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
            chat_id=context.chat_id,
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
        # ``None`` от детектора/модели — отказ, а не «чисто»: такой вердикт
        # уходит в degraded (review), чтобы не притворяться проверенным.
        failed = any(findings is None for findings in results)
        if model is not None and assessment is None:
            failed = True

        all_findings: list[Finding] = []
        for findings in results:
            if findings:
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

        # 6. Эскалация в LLM, если правила сомневаются.
        verdict = await self._escalate(prepared, verdict, deadline)

        if failed:
            # Часть проверки не отработала: даже если найденного мало,
            # вердикт не может быть «чисто» — только review без наказания.
            logger.warning("часть детекторов не ответила, вердикт degraded (fail-closed)")
            verdict = _degraded(verdict, "detector failure")

        elapsed = time.monotonic() - start
        logger.debug(
            "анализ занял %.3f c: findings=%d, action=%s",
            elapsed,
            len(verdict.findings),
            verdict.action.value,
        )
        return verdict

    # --- LLM-эскалация -------------------------------------------------

    def needs_llm(self, verdict: Verdict) -> bool:
        """Нужна ли эскалация: правила в «неуверенной» зоне.

        Зона — ``[review * ratio, block)``. Ниже неё сообщение чистое (модель
        только тратит бюджет), выше — правила уже вынесли блок. Чёрный
        список (``force_action``) решён правилами и моделью не отменяется.
        """
        if self.llm_router is None:
            return False
        if verdict.forced:
            return False
        if verdict.action is VerdictAction.BLOCK:
            return False
        thresholds = self.ruleset.thresholds
        floor = int(thresholds.review * self.llm_escalate_ratio)
        return verdict.score > 0 and floor <= verdict.score < thresholds.block

    async def _escalate(
        self,
        context: AnalysisContext,
        verdict: Verdict,
        deadline: float,
    ) -> Verdict:
        """Спросить LLM в «неуверенной» зоне; сбой модели — ``degraded``."""
        if not self.needs_llm(verdict):
            return verdict

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("общий таймаут израсходован детекторами, LLM не вызывается")
            return _degraded(verdict)

        try:
            # Ждём не больше остатка общего бюджета, а не полный AI_TIMEOUT_S.
            answer = await asyncio.wait_for(self._ask_llm(context), timeout=remaining)
            if answer is None or getattr(answer, "degraded", False):
                reason = getattr(answer, "reason", "") or "no_answer"
                logger.warning("LLM не дал вердикта (%s), вердикт degraded", reason)
                return _degraded(verdict)
            return self._merge(verdict, answer)
        except TimeoutError:
            logger.warning("LLM не уложился в остаток %.3f c, вердикт degraded", remaining)
        except Exception:
            logger.exception("LLM-эскалация завершилась ошибкой, вердикт degraded")
        return _degraded(verdict)

    async def _ask_llm(self, context: AnalysisContext) -> LLMVerdict | None:
        """Вызов роутера с chat_id из контекста (для кеша, бюджета, метрик)."""
        if self.llm_router is None:
            return None
        chat_id = context.chat_id if context.chat_id is not None else ANONYMOUS_CHAT_ID
        return await self.llm_router.analyze(context.normalized or context.text, chat_id=chat_id)

    def _merge(self, verdict: Verdict, answer: LLMVerdict) -> Verdict:
        """Слить находки модели с вердиктом правил, не ослабляя его."""
        extra = self._llm_verdict_findings(answer)
        if not extra:
            # Модель считает текст чистым: правила она не понижает.
            return verdict
        thresholds = self.ruleset.thresholds
        merged = aggregate(
            (*verdict.findings, *extra),
            review_threshold=thresholds.review,
            block_threshold=thresholds.block,
            max_score=thresholds.max_score,
        )
        logger.info(
            "LLM-эскалация: находок %d, score %d -> %d, action %s",
            len(extra),
            verdict.score,
            merged.score,
            merged.action.value,
        )
        return merged

    def _llm_verdict_findings(self, answer: LLMVerdict) -> tuple[Finding, ...]:
        """Находки из вердикта модели; «чисто» и нулевой score дают пусто."""
        # Приводим к перечислению: мусор от модели -> исключение -> degraded.
        action = VerdictAction(answer.verdict)
        if action is VerdictAction.ALLOW or answer.score <= 0:
            return ()
        thresholds = self.ruleset.thresholds
        # Слово модели важнее её score: «review» и «block» не должны терять
        # смысл из-за заниженной оценки, но и выше порога чата не поднимаемся.
        floor = thresholds.block if action is VerdictAction.BLOCK else thresholds.review
        score = min(MAX_SCORE, max(answer.score, floor))
        reasons = [str(reason) for reason in (answer.reasons or ())]
        explain = "; ".join(reasons) if reasons else "вердикт модели без пояснений"
        return (
            Finding(
                rule_id=f"llm_{action.value}",
                title=f"LLM: {action.value}",
                category=Category.SUSPICIOUS,
                severity=Severity.from_score(score),
                score=score,
                action_hint=ActionHint.BLOCK
                if action is VerdictAction.BLOCK
                else ActionHint.REVIEW,
                detector=LLM_DETECTOR,
                explain=explain,
                evidence=f"model={answer.model or 'unknown'}, confidence={answer.confidence:.2f}",
            ),
        )


def _degraded(verdict: Verdict, reason: str = "") -> Verdict:
    """Fail-closed: вердикт не ниже ``review`` и помечен ``degraded``.

    Находки и score сохраняются — админ видит, что нашлось, — но решение
    по такому сообщению никогда не «чисто» и не наказывается автоматически.
    """
    action = verdict.action
    if action is VerdictAction.ALLOW:
        action = VerdictAction.REVIEW
    logger.debug("вердикт degraded%s", f": {reason}" if reason else "")
    return replace(verdict, action=action, degraded=True)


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
    llm_router: Any = None,
    llm_escalate_ratio: float = DEFAULT_LLM_ESCALATE_RATIO,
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
        llm_router=llm_router,
        llm_escalate_ratio=llm_escalate_ratio,
    )
