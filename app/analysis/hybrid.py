"""Гибридный скор: score = w_regex * regex + w_model * model.

Применяется только если модель ответила. Без ответа (сбой, breaker, пустой
текст) находки правил возвращаются как есть: падение сервиса не ослабляет
фильтр.

Смешивание делается над находками, а не над итоговым Verdict: сервис потом
пересчитывает вердикт через `aggregate` с порогами чата, и смешанный score
обязан пережить эту пересборку. Агрегат берёт максимум, а смешивание
монотонно, поэтому итог равен смеси максимума правил и оценки модели
(бонус за несколько категорий добавляется сверху, как и раньше).
`force_action` находок сохраняется: жёсткие правила модель не отменяет.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from app.analysis.base import MAX_SCORE, Finding, Severity
from app.analysis.detectors.classifier import (
    DEFAULT_MAX_FINDING_SCORE,
    ModelAssessment,
    model_findings,
)

HYBRID_DETECTOR = "classifier"


def blend_score(regex: float, model: float, w_regex: float, w_model: float) -> int:
    """Смесь двух оценок: regex в баллах 0..100, model - долей 0..1."""
    value = round(w_regex * regex + w_model * model * MAX_SCORE)
    return max(0, min(MAX_SCORE, value))


def blend_findings(
    regex_findings: Sequence[Finding],
    assessment: ModelAssessment | None,
    *,
    w_regex: float,
    w_model: float,
    max_model_only_score: int = DEFAULT_MAX_FINDING_SCORE,
) -> tuple[Finding, ...]:
    """Применить гибридный скор; `assessment is None` - вернуть правила без изменений."""
    findings = tuple(regex_findings)
    if assessment is None:
        return findings

    if not findings:
        # Правил нет: вклад модели - только её доля, и ниже порога блока.
        if not assessment.flagged:
            return ()
        points = min(max_model_only_score, blend_score(0, assessment.risk, w_regex, w_model))
        if points <= 0:
            return ()
        return model_findings(assessment, points, HYBRID_DETECTOR)

    blended: list[Finding] = []
    for finding in findings:
        points = blend_score(finding.score, assessment.risk, w_regex, w_model)
        note = f"hybrid {finding.score}->{points} model={assessment.risk:.2f}"
        blended.append(
            replace(
                finding,
                score=points,
                severity=Severity.from_score(points),
                evidence=f"{finding.evidence}; {note}" if finding.evidence else note,
            )
        )
    return tuple(blended)
