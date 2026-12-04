"""Целостность rules.json: список правил не должен разъезжаться с кодом."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

RULES_PATH = Path(__file__).resolve().parents[1] / "app/analysis/data/rules.json"

KNOWN_DETECTORS = {"keywords", "links", "forwarded", "mentions", "profile"}
KNOWN_ACTIONS = {"contribute", "review", "block", "review_no_punish"}
KNOWN_KINDS = {
    "regex",
    "invite",
    "mention",
    "message_link",
    "repost",
    "shortener",
    "obfuscated",
    "ip",
    "email",
    "deny_list",
    "deny_source",
    "unicode_ratio",
    "length",
}
FLAG_MAP = {
    "i": re.IGNORECASE,
    "u": re.UNICODE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "x": re.VERBOSE,
}


def load_rules() -> dict:
    with RULES_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def test_rules_file_loads_and_has_thresholds() -> None:
    data = load_rules()
    assert data["version"] == 1
    assert len(data["rules"]) >= 20
    thresholds = data["thresholds"]
    assert 0 < thresholds["review"] < thresholds["block"] <= thresholds["max_score"]


def test_categories_are_defined_and_each_has_rules() -> None:
    data = load_rules()
    defined = set(data["categories"])
    used = {rule["category"] for rule in data["rules"]}
    assert used <= defined, f"неизвестные категории: {used - defined}"
    assert defined <= used, f"категории без правил: {defined - used}"


def test_rule_ids_are_unique() -> None:
    ids = [rule["id"] for rule in load_rules()["rules"]]
    duplicates = {rule_id for rule_id in ids if ids.count(rule_id) > 1}
    assert not duplicates, f"дубли id: {duplicates}"


def test_rule_fields_and_scores_are_valid() -> None:
    data = load_rules()
    ranges = data["severity_ranges"]
    required = {
        "id",
        "title",
        "category",
        "detector",
        "severity",
        "score",
        "action_hint",
        "mvp",
        "enabled",
        "explain",
        "match",
        "examples",
    }
    for rule in data["rules"]:
        rule_id = rule["id"]
        assert required <= set(rule), f"{rule_id}: нет полей {required - set(rule)}"
        assert isinstance(rule["score"], int), f"{rule_id}: score не int"
        assert 0 <= rule["score"] <= data["thresholds"]["max_score"], rule_id
        assert rule["severity"] in ranges, rule_id
        low, high = ranges[rule["severity"]]
        assert low <= rule["score"] <= high, f"{rule_id}: score вне {rule['severity']}"
        assert rule["detector"] in KNOWN_DETECTORS, rule_id
        assert rule["action_hint"] in KNOWN_ACTIONS, rule_id
        assert isinstance(rule["mvp"], bool) and isinstance(rule["enabled"], bool), rule_id
        assert rule.get("force_action") in {None, "block"}, rule_id


def test_match_kinds_known_and_regex_compiles() -> None:
    for rule in load_rules()["rules"]:
        match = rule["match"]
        kind = match["kind"]
        assert kind in KNOWN_KINDS, f"{rule['id']}: неизвестный kind {kind}"
        if kind != "regex":
            continue
        assert match["patterns"], f"{rule['id']}: пустой список паттернов"
        assert match["target"] in {"raw", "normalized"}, rule["id"]
        unknown_flags = set(match.get("flags", "")) - set(FLAG_MAP)
        assert not unknown_flags, f"{rule['id']}: флаги {unknown_flags}"
        flags = sum(FLAG_MAP[char] for char in match.get("flags", ""))
        for pattern in match["patterns"]:
            try:
                re.compile(pattern, flags)
            except re.error as exc:  # pragma: no cover - сообщение для отладки
                pytest.fail(f"{rule['id']}: {pattern!r} не компилируется: {exc}")


def test_examples_are_present_and_non_empty() -> None:
    for rule in load_rules()["rules"]:
        examples = rule["examples"]
        assert examples.get("positive"), f"{rule['id']}: нет positive"
        assert examples.get("negative"), f"{rule['id']}: нет negative"
        assert all(isinstance(item, str) and item for item in examples["positive"])
        assert all(isinstance(item, str) and item for item in examples["negative"])
