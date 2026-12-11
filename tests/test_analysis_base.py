"""Базовые типы анализа и агрегация score."""

from __future__ import annotations

import pytest

from app.analysis.base import (
    ActionHint,
    AnalysisInput,
    Category,
    Detector,
    Finding,
    Severity,
    VerdictAction,
    aggregate,
)


def make_finding(
    rule_id: str = "r1",
    *,
    category: Category = Category.SPAM,
    score: int = 25,
    action_hint: ActionHint = ActionHint.CONTRIBUTE,
    force_action: str | None = None,
    sensitive: bool = False,
) -> Finding:
    return Finding(
        rule_id=rule_id,
        title=rule_id,
        category=category,
        severity=Severity.from_score(score),
        score=score,
        action_hint=action_hint,
        detector="test",
        force_action=force_action,
        sensitive=sensitive,
    )


def test_severity_boundaries() -> None:
    assert Severity.from_score(0) is Severity.INFO
    assert Severity.from_score(9) is Severity.INFO
    assert Severity.from_score(10) is Severity.LOW
    assert Severity.from_score(29) is Severity.LOW
    assert Severity.from_score(30) is Severity.MEDIUM
    assert Severity.from_score(49) is Severity.MEDIUM
    assert Severity.from_score(50) is Severity.HIGH
    assert Severity.from_score(69) is Severity.HIGH
    assert Severity.from_score(70) is Severity.CRITICAL
    assert Severity.from_score(100) is Severity.CRITICAL


def test_finding_rejects_score_out_of_range() -> None:
    with pytest.raises(ValueError, match="score"):
        make_finding(score=101)


def test_finding_rejects_unknown_force_action() -> None:
    with pytest.raises(ValueError, match="force_action"):
        make_finding(force_action="delete")


def test_empty_findings_allow() -> None:
    verdict = aggregate([])
    assert verdict.action is VerdictAction.ALLOW
    assert verdict.score == 0
    assert verdict.findings == ()
    assert verdict.categories == ()
    assert verdict.triggered is False
    assert verdict.top_finding is None


def test_aggregation_uses_max_and_category_bonus() -> None:
    verdict = aggregate(
        [
            make_finding("a", category=Category.SPAM, score=25),
            make_finding("b", category=Category.RECRUITMENT, score=40),
        ]
    )
    assert verdict.score == 50
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.categories == (Category.RECRUITMENT, Category.SPAM)


def test_category_bonus_is_capped() -> None:
    findings = [
        make_finding(f"r{index}", category=category, score=20)
        for index, category in enumerate(Category)
    ]
    verdict = aggregate(findings)
    assert len(verdict.categories) == len(Category)
    assert verdict.score == 40


def test_score_is_capped_at_100() -> None:
    findings = [
        make_finding(f"r{index}", category=category, score=95)
        for index, category in enumerate(list(Category)[:4])
    ]
    assert aggregate(findings).score == 100


def test_force_action_ignores_thresholds() -> None:
    verdict = aggregate([make_finding("r", score=5, force_action="block")])
    assert verdict.action is VerdictAction.BLOCK
    assert verdict.forced is True


def test_sensitive_rule_not_punished() -> None:
    verdict = aggregate(
        [
            make_finding(
                "self_harm",
                category=Category.SELF_HARM,
                score=50,
                action_hint=ActionHint.REVIEW_NO_PUNISH,
                sensitive=True,
            )
        ]
    )
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.no_punish is True
    assert verdict.punishable is False


def test_sensitive_plus_punishable_rule_stays_punishable() -> None:
    """Самоповреждение отменяет наказание, даже если рядом сработал спам.

    Действие становится REVIEW: сообщение не удаляется автоматически, а
    уходит админам, и автору отправляется ссылка на помощь. Наказывать
    человека в кризисном состоянии нельзя, даже если в том же сообщении
    была реклама.
    """
    verdict = aggregate(
        [
            make_finding(
                "self_harm",
                category=Category.SELF_HARM,
                score=50,
                action_hint=ActionHint.REVIEW_NO_PUNISH,
                sensitive=True,
            ),
            make_finding(
                "recr",
                category=Category.RECRUITMENT,
                score=80,
                action_hint=ActionHint.BLOCK,
            ),
        ]
    )
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.no_punish is True
    assert verdict.punishable is False


def test_custom_thresholds() -> None:
    finding = make_finding(score=45)
    blocked = aggregate([finding], review_threshold=10, block_threshold=40)
    allowed = aggregate([finding], review_threshold=50, block_threshold=90)
    assert blocked.action is VerdictAction.BLOCK
    assert allowed.action is VerdictAction.ALLOW


def test_invalid_thresholds() -> None:
    with pytest.raises(ValueError, match="review_threshold"):
        aggregate([], review_threshold=80, block_threshold=70)


def test_zero_review_threshold_does_not_flag_clean_text() -> None:
    """`/threshold 0 70`: порог 0 не должен отправлять на проверку чистый текст."""
    verdict = aggregate([], review_threshold=0, block_threshold=70)

    assert verdict.action is VerdictAction.ALLOW
    assert verdict.score == 0
    assert verdict.triggered is False


def test_zero_block_threshold_does_not_block_clean_text() -> None:
    """`/threshold 0 0` невозможен, но block=0 не должен блокировать пустоту."""
    verdict = aggregate([], review_threshold=0, block_threshold=0)

    assert verdict.action is VerdictAction.ALLOW


def test_zero_review_threshold_flags_any_finding() -> None:
    """А вот любая находка при пороге 0 — уже повод для проверки."""
    verdict = aggregate([make_finding(score=5)], review_threshold=0, block_threshold=70)

    assert verdict.action is VerdictAction.REVIEW
    assert verdict.triggered is True


def test_analysis_input_normalized_fallback() -> None:
    content = AnalysisInput(text="Привет", normalized="")
    assert content.effective_text == "Привет"
    normalized = AnalysisInput(text="Привет", normalized="привет")
    assert normalized.effective_text == "привет"


def test_detector_protocol_is_runtime_checkable() -> None:
    class StubDetector:
        name = "stub"

        def detect(self, content: AnalysisInput) -> list[Finding]:
            return []

    assert isinstance(StubDetector(), Detector)
    assert not isinstance(object(), Detector)
