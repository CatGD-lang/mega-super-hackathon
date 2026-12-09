"""Keywords-правила: примеры из rules.json должны срабатывать как заявлено."""

from __future__ import annotations

import pytest

from app.analysis import registry
from app.analysis.base import AnalysisInput
from app.analysis.detectors.classifier import ClassifierSettings
from app.analysis.detectors.keywords import KeywordsDetector
from app.analysis.registry import RegistryError, build_detectors
from app.analysis.rules import Rule, load_ruleset

RULESET = load_ruleset()
KEYWORD_RULES = RULESET.select(detector="keywords")


def test_ruleset_has_keyword_rules() -> None:
    assert KEYWORD_RULES
    assert all(isinstance(rule, Rule) for rule in KEYWORD_RULES)


@pytest.mark.parametrize("rule", KEYWORD_RULES, ids=lambda rule: rule.id)
def test_positive_examples_trigger_rule(rule: Rule) -> None:
    detector = KeywordsDetector([rule])
    for text in rule.examples["positive"]:
        findings = detector.detect(AnalysisInput(text=text))
        assert any(finding.rule_id == rule.id for finding in findings), text


@pytest.mark.parametrize("rule", KEYWORD_RULES, ids=lambda rule: rule.id)
def test_negative_examples_do_not_trigger_rule(rule: Rule) -> None:
    detector = KeywordsDetector([rule])
    for text in rule.examples["negative"]:
        findings = detector.detect(AnalysisInput(text=text))
        assert all(finding.rule_id != rule.id for finding in findings), text


def test_obfuscated_text_still_triggers() -> None:
    detector = KeywordsDetector([RULESET.by_id["recr_join_call"]])
    findings = detector.detect(AnalysisInput(text="Пeрeходи в нaш тeлeграм-кaнал"))
    assert [finding.rule_id for finding in findings] == ["recr_join_call"]


def test_finding_contains_evidence_and_category() -> None:
    detector = KeywordsDetector([RULESET.by_id["self_harm"]])
    findings = detector.detect(AnalysisInput(text="Думаю о суициде"))
    assert len(findings) == 1
    finding = findings[0]
    assert finding.evidence
    assert finding.category.value == "SELF_HARM"
    assert finding.sensitive is True


def test_precomputed_normalization_is_used() -> None:
    detector = KeywordsDetector([RULESET.by_id["extremism_join"]])
    content = AnalysisInput(text="не важно", normalized="вступай в игил")
    assert detector.detect(content)


def test_registry_builds_only_requested_detectors() -> None:
    detectors = build_detectors(RULESET, only={"keywords"})
    assert len(detectors) == 1
    assert detectors[0].name == "keywords"
    assert len(detectors[0].rules) == len(KEYWORD_RULES)


def test_registry_rejects_unknown_detector() -> None:
    with pytest.raises(RegistryError, match="неизвестные"):
        build_detectors(RULESET, only={"telepathy"})


def test_registry_rejects_rule_without_implementation(monkeypatch: pytest.MonkeyPatch) -> None:
    # Включённое правило ссылается на детектор без реализации: ошибка сборки, не тихий пропуск.
    monkeypatch.delitem(registry.BUILDERS, "mentions")
    with pytest.raises(RegistryError, match=r"нет реализации детекторов: \['mentions'\]"):
        build_detectors(RULESET, classifier=ClassifierSettings())


def test_registry_builds_all_mvp_detectors() -> None:
    detectors = build_detectors(RULESET)
    names = {detector.name for detector in detectors}
    expected = {rule.detector for rule in RULESET.select()}
    assert names == expected
    assert "links" in names


def test_registry_builds_every_known_detector_when_forced() -> None:
    # profile-правила выключены в rules.json, но реализация есть: при
    # принудительном включении реестр собирает все детекторы без ошибок.
    detectors = build_detectors(RULESET, mvp_only=False, enabled_only=False)
    assert "profile" in {detector.name for detector in detectors}
