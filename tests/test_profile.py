"""Детектор профиля: CJK/RTL, длина, ссылки и спам-слова в имени."""

from __future__ import annotations

import pytest

from app.analysis.base import AnalysisInput
from app.analysis.detectors.profile import ProfileDetector
from app.analysis.registry import build_detectors
from app.analysis.rules import Rule, load_ruleset

RULESET = load_ruleset()
PROFILE_RULES = RULESET.select(detector="profile", mvp_only=False, enabled_only=False)


def _ids(detector: ProfileDetector, **kwargs: str) -> set[str]:
    return {f.rule_id for f in detector.detect(AnalysisInput(text="x", **kwargs))}


def test_profile_rules_present_and_disabled_by_default() -> None:
    assert PROFILE_RULES
    assert RULESET.select(detector="profile") == ()


def test_default_registry_does_not_build_profile() -> None:
    assert all(d.name != "profile" for d in build_detectors(RULESET))


def test_registry_builds_profile_when_forced() -> None:
    detectors = build_detectors(RULESET, only={"profile"}, mvp_only=False, enabled_only=False)
    assert [d.name for d in detectors] == ["profile"]


@pytest.mark.parametrize("rule", PROFILE_RULES, ids=lambda rule: rule.id)
def test_rule_examples(rule: Rule) -> None:
    detector = ProfileDetector([rule], extra_checks=False)
    for name in rule.examples["positive"]:
        assert _ids(detector, author_name=name) == {rule.id}, name
    for name in rule.examples["negative"]:
        assert _ids(detector, author_name=name) == set(), name


def test_rtl_name_triggers() -> None:
    detector = ProfileDetector([RULESET.by_id["profile_cjk_rtl"]])
    assert _ids(detector, author_name="مرحبا بالعالم") == {"profile_cjk_rtl"}


def test_username_is_checked_too() -> None:
    detector = ProfileDetector([RULESET.by_id["profile_long_name"]])
    assert _ids(detector, author_username="a" * 60) == {"profile_long_name"}


def test_link_and_at_in_name() -> None:
    detector = ProfileDetector([])
    assert _ids(detector, author_name="Анна t.me/spam_channel") == {"profile_link_in_name"}
    assert _ids(detector, author_name="Иван @promo_bot") == {"profile_link_in_name"}


def test_spam_words_in_name() -> None:
    detector = ProfileDetector([])
    assert _ids(detector, author_name="Казино 24/7") == {"profile_spam_words"}


def test_clean_names_and_missing_author() -> None:
    detector = ProfileDetector(PROFILE_RULES)
    assert _ids(detector, author_name="Иван Петров", author_username="ivan_petrov") == set()
    assert detector.detect(AnalysisInput(text="x")) == ()


def test_rejects_foreign_rule_kind() -> None:
    with pytest.raises(ValueError, match="profile"):
        ProfileDetector([RULESET.by_id["recr_join_call"]])
