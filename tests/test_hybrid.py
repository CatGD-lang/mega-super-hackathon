"""Гибридный скор: веса, отсутствие ответа модели, интеграция в менеджер, username."""

from __future__ import annotations

import json

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    VerdictAction,
    aggregate,
)
from app.analysis.detectors.classifier import (
    ClassifierDetector,
    ClassifierSettings,
    ModelAssessment,
)
from app.analysis.hybrid import blend_findings, blend_score
from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.rules import load_ruleset

RULESET = load_ruleset()
URL = "http://model.local/classify"
SPAM_TEXT = "Переходи в наш телеграм-канал t.me/+AbCdEf"


def _finding(score: int, *, force: str | None = None) -> Finding:
    return Finding(
        rule_id="r1",
        title="t",
        category=Category.SPAM,
        severity=Severity.from_score(score),
        score=score,
        action_hint=ActionHint.REVIEW,
        detector="keywords",
        force_action=force,
    )


def _assessment(risk: float, *, flagged: bool = True) -> ModelAssessment:
    cats = (Category.SCAM,) if flagged else ()
    return ModelAssessment("scam" if flagged else "ok", risk, risk, flagged, cats)


def test_blend_score_formula_and_clamp() -> None:
    assert blend_score(80, 0.5, 0.6, 0.4) == 68  # 48 + 20
    assert blend_score(100, 1.0, 0.6, 0.4) == 100
    assert blend_score(100, 1.0, 1.0, 1.0) == 100  # потолок
    assert blend_score(0, 0.0, 0.6, 0.4) == 0


def test_no_model_answer_keeps_regex_findings_untouched() -> None:
    findings = (_finding(90), _finding(40))
    assert blend_findings(findings, None, w_regex=0.6, w_model=0.4) == findings


def test_model_clean_does_not_weaken_block() -> None:
    """Ответ модели «чисто» (risk=0) не должен снижать score regex-находки."""
    # blend(100, 0.0, 0.6, 0.4) = 60; max(100, 60) = 100
    (result,) = blend_findings(
        [_finding(100, force="block")], _assessment(0.0, flagged=False), w_regex=0.6, w_model=0.4
    )
    assert result.score == 100
    assert result.force_action == "block"
    # Любой промежуточный score тоже не падает
    (mid,) = blend_findings(
        [_finding(70)], _assessment(0.0, flagged=False), w_regex=0.6, w_model=0.4
    )
    assert mid.score == 70


def test_blend_applies_weights_to_findings() -> None:
    # blend(80, 0.5) = 68; max(80, 68) = 80 — модель не ослабляет.
    (blended,) = blend_findings([_finding(80)], _assessment(0.5), w_regex=0.6, w_model=0.4)
    assert blended.score == 80
    assert blended.severity is Severity.CRITICAL  # 80 попадает в диапазон CRITICAL (70-100)
    assert "hybrid 80->80" in (blended.evidence or "")


def test_model_only_is_weighted_and_capped() -> None:
    findings = blend_findings([], _assessment(0.9), w_regex=0.6, w_model=0.4)
    assert [f.score for f in findings] == [36]
    capped = blend_findings([], _assessment(1.0), w_regex=0.0, w_model=1.0)
    assert [f.score for f in capped] == [69]
    assert blend_findings([], _assessment(0.0, flagged=False), w_regex=0.6, w_model=0.4) == ()


def test_force_action_survives_blend() -> None:
    # blend(100, 0.0) = 60; max(100, 60) = 100 — модель не снижает score правила.
    (blended,) = blend_findings(
        [_finding(100, force="block")], _assessment(0.0, flagged=False), w_regex=0.6, w_model=0.4
    )
    assert blended.score == 100
    assert aggregate([blended]).action is VerdictAction.BLOCK


def test_model_clean_keeps_regex_action() -> None:
    """«Чисто» от модели не меняет действие: 100 и 70 без force - BLOCK, 40 - REVIEW."""
    clean = _assessment(0.0, flagged=False)
    for score, expected in (
        (100, VerdictAction.BLOCK),
        (70, VerdictAction.BLOCK),
        (40, VerdictAction.REVIEW),
    ):
        verdict = aggregate(blend_findings([_finding(score)], clean, w_regex=0.6, w_model=0.4))
        assert verdict.action is expected, score
        assert verdict.score == score
        assert not verdict.forced


def test_settings_weights_from_env() -> None:
    defaults = ClassifierSettings.from_env({"CLASSIFIER_URL": URL})
    assert (defaults.w_regex, defaults.w_model) == (0.6, 0.4)
    assert (defaults.failure_threshold, defaults.cooldown) == (3, 30.0)

    custom = ClassifierSettings.from_env(
        {
            "CLASSIFIER_URL": URL,
            "CLASSIFIER_W_REGEX": "0.7",
            "CLASSIFIER_W_MODEL": "0.3",
            "CLASSIFIER_FAILURES": "5",
            "CLASSIFIER_COOLDOWN": "12",
        }
    )
    assert (custom.w_regex, custom.w_model) == (0.7, 0.3)
    assert (custom.failure_threshold, custom.cooldown) == (5, 12.0)

    broken = ClassifierSettings.from_env(
        {
            "CLASSIFIER_W_REGEX": "x",
            "CLASSIFIER_W_MODEL": "-1",
            "CLASSIFIER_FAILURES": "0",
            "CLASSIFIER_COOLDOWN": "nan",
        }
    )
    assert (broken.w_regex, broken.w_model) == (0.6, 0.4)
    assert (broken.failure_threshold, broken.cooldown) == (3, 30.0)

    zero = ClassifierSettings.from_env({"CLASSIFIER_W_REGEX": "0", "CLASSIFIER_W_MODEL": "0"})
    assert (zero.w_regex, zero.w_model) == (0.6, 0.4)


class _Transport:
    def __init__(self, response: object) -> None:
        self.response = response
        self.calls = 0

    def __call__(self, url: str, body: bytes, timeout: float) -> bytes:
        self.calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        return json.dumps(self.response).encode()


def _manager(transport: _Transport, **kwargs: object):
    manager = create_manager(
        RULESET, only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    model = ClassifierDetector(URL, transport=transport, **kwargs)  # type: ignore[arg-type]
    manager.detectors = (*manager.detectors, model)
    return manager


async def _score(manager, text: str = SPAM_TEXT) -> int:
    return (await manager.analyze(AnalysisContext(text=text))).score


async def test_manager_hybrid_matches_pure_regex_when_model_down() -> None:
    pure = create_manager(
        RULESET, only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    expected = await pure.analyze(AnalysisContext(text=SPAM_TEXT))
    assert expected.triggered

    down = _Transport(OSError("down"))
    verdict = await _manager(down).analyze(AnalysisContext(text=SPAM_TEXT))

    assert down.calls == 1
    assert verdict.score == expected.score
    assert verdict.action == expected.action
    assert verdict.findings == expected.findings


async def test_manager_hybrid_blends_when_model_answers() -> None:
    pure = create_manager(
        RULESET, only_detectors=["keywords", "links"], classifier=ClassifierSettings()
    )
    regex_score = (await pure.analyze(AnalysisContext(text=SPAM_TEXT))).score

    answering = _Transport({"label": "scam", "score": 1.0, "categories": ["SCAM"]})
    blended = await _score(_manager(answering))
    clean = await _score(_manager(_Transport({"label": "ok", "score": 0.9, "categories": []})))

    assert clean >= regex_score  # модель сказала «чисто» — скор не падает ниже regex
    assert blended >= regex_score  # модель подтвердила spam — скор не ниже regex
    assert answering.calls == 1
    # Смесь реально применяется: risk=1.0 поднимает скор (regex < 100), «чисто» его не меняет.
    assert regex_score < 100
    assert blended > regex_score
    assert clean == regex_score


async def test_model_only_message_goes_to_review_not_block() -> None:
    transport = _Transport({"label": "scam", "score": 1.0, "categories": ["SCAM"]})
    manager = _manager(transport, w_regex=0.0, w_model=1.0)
    verdict = await manager.analyze(AnalysisContext(text="Привет, как дела?"))
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.score == 69


async def test_manager_clean_model_keeps_block_and_review() -> None:
    # Инвайт (80, без force_action) остаётся BLOCK, призыв в канал (45) - REVIEW.
    clean = _Transport({"label": "ok", "score": 0.9, "categories": []})
    block = await _manager(clean).analyze(
        AnalysisContext(text="Вступайте в наш канал: t.me/+AbCdEfGhIj1234")
    )
    review = await _manager(clean).analyze(AnalysisContext(text="Переходи в наш телеграм-канал"))
    assert clean.calls == 2
    assert (block.action, block.forced) == (VerdictAction.BLOCK, False)
    assert review.action is VerdictAction.REVIEW


async def test_open_breaker_does_not_break_manager() -> None:
    transport = _Transport(OSError("down"))
    manager = _manager(transport, failure_threshold=1, cooldown=1000)
    first = await manager.analyze(AnalysisContext(text=SPAM_TEXT))
    second = await manager.analyze(AnalysisContext(text=SPAM_TEXT))
    assert transport.calls == 1  # второй раз breaker уже открыт
    assert first.score == second.score > 0


async def test_author_username_reaches_detectors() -> None:
    seen: list[str | None] = []

    class Spy:
        name = "spy"

        def detect(self, content):
            seen.append(content.author_username)
            return ()

    manager = create_manager(RULESET, only_detectors=["keywords"], classifier=ClassifierSettings())
    manager.detectors = (Spy(),)  # type: ignore[assignment]
    await manager.analyze(AnalysisContext(text="привет", author_username="ivan_p"))
    assert seen == ["ivan_p"]


async def test_service_passes_username_to_analysis(db) -> None:
    from app.db.repositories import Repositories
    from app.services.moderation import ModerationRequest, ModerationService

    contexts: list[AnalysisContext] = []

    class SpyManager:
        async def analyze(self, context: AnalysisContext):
            contexts.append(context)
            return aggregate([])

    service = ModerationService(SpyManager(), Repositories.from_connection(db))  # type: ignore[arg-type]
    await service.handle(ModerationRequest(chat_id=-1, user_id=5, text="привет", username="ivan"))
    assert [c.author_username for c in contexts] == ["ivan"]
