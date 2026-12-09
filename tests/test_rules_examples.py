"""Примеры links/forwarded/mentions-правил из rules.json срабатывают как заявлено.

Keywords и profile проверяются в test_keywords.py и test_profile.py. Здесь пример
идёт через менеджер, как сообщение в боте (нормализация и извлечение ссылок), но
детектор собран только с проверяемым правилом. Пример вида `forward from @name`
или `forward_origin: @name` описывает не текст, а источник пересылки: он
превращается в поле `forwarded`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.analysis.detectors.classifier import ClassifierSettings
from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.registry import BUILDERS
from app.analysis.rules import Rule, RuleError, load_ruleset

RULES_PATH = Path(__file__).resolve().parent.parent / "app" / "analysis" / "data" / "rules.json"
RULESET = load_ruleset()
DETECTORS = ("links", "forwarded", "mentions")
RULES = [
    rule
    for rule in RULESET.select(mvp_only=False, enabled_only=False)
    if rule.detector in DETECTORS
]
FORWARD_RE = re.compile(r"^(?:forward from|forward_origin:)\s*@(\w+)$")


def _context(example: str) -> AnalysisContext:
    forward = FORWARD_RE.match(example)
    if forward is None:
        return AnalysisContext(text=example)
    name = forward.group(1)
    chat = {"id": -1001234567890, "title": name, "username": name}
    return AnalysisContext(text="", forwarded={"forward_from_chat": chat})


async def _rule_ids(rule: Rule, example: str) -> set[str]:
    manager = create_manager(
        RULESET, only_detectors=[rule.detector], classifier=ClassifierSettings()
    )
    manager.detectors = (BUILDERS[rule.detector]([rule]),)
    verdict = await manager.analyze(_context(example))
    return {finding.rule_id for finding in verdict.findings}


def test_rules_of_all_three_detectors_are_checked() -> None:
    assert {rule.detector for rule in RULES} == set(DETECTORS)


def test_every_detector_has_example_checks() -> None:
    # keywords: test_keywords.py, profile: test_profile.py, остальные - здесь.
    assert {rule.detector for rule in RULESET.rules} <= {"keywords", "profile", *DETECTORS}


@pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.id)
async def test_positive_examples_trigger_rule(rule: Rule) -> None:
    for example in rule.examples["positive"]:
        assert rule.id in await _rule_ids(rule, example), example


@pytest.mark.parametrize("rule", RULES, ids=lambda rule: rule.id)
async def test_negative_examples_do_not_trigger_rule(rule: Rule) -> None:
    for example in rule.examples["negative"]:
        assert rule.id not in await _rule_ids(rule, example), example


@pytest.mark.parametrize(
    ("examples", "message"),
    [
        (None, "нет examples"),
        ({"positive": [], "negative": ["x"]}, "examples.positive"),
        ({"positive": ["x"]}, "examples.negative"),
        ({"positive": ["x"], "negative": ["  "]}, "examples.negative"),
    ],
)
def test_rule_without_valid_examples_is_rejected(
    tmp_path: Path, examples: dict | None, message: str
) -> None:
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    rule = data["rules"][0]
    if examples is None:
        del rule["examples"]
    else:
        rule["examples"] = examples
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(RuleError, match=message):
        load_ruleset(path)
