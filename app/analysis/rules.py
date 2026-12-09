"""Загрузка и валидация `rules.json`.

Код не содержит правил: он только читает JSON, компилирует регэкспы и
отдаёт типизированные `Rule`. Ошибка в данных должна падать на старте,
а не превращаться в молча пропущенное правило.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from app.analysis.base import (
    SEVERITY_RANGES,
    ActionHint,
    Category,
    Finding,
    Severity,
)

DEFAULT_RULES_PATH = Path(__file__).with_name("data") / "rules.json"
KNOWN_DETECTORS = frozenset({"keywords", "links", "forwarded", "mentions", "profile"})
KNOWN_KINDS = frozenset(
    {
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
)
FLAG_MAP = {
    "i": re.IGNORECASE,
    "u": re.UNICODE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "x": re.VERBOSE,
}


class RuleError(ValueError):
    """`rules.json` содержит неизвестное или противоречивое значение."""


@dataclass(frozen=True, slots=True)
class Thresholds:
    review: int = 30
    block: int = 70
    max_score: int = 100

    def __post_init__(self) -> None:
        if not 0 <= self.review <= self.block <= self.max_score:
            raise RuleError(
                "нужно 0 <= review <= block <= max_score, "
                f"получено {self.review}/{self.block}/{self.max_score}"
            )


@dataclass(frozen=True, slots=True)
class CategoryInfo:
    label: str
    description: str


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    title: str
    category: Category
    detector: str
    severity: Severity
    score: int
    action_hint: ActionHint
    mvp: bool
    enabled: bool
    explain: str
    match: Mapping[str, Any] = field(default_factory=dict)
    examples: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    force_action: str | None = None
    sensitive: bool = False
    patterns: tuple[re.Pattern[str], ...] = ()
    target: str = "normalized"

    @property
    def kind(self) -> str:
        return str(self.match.get("kind", ""))

    def to_finding(self, detector: str, evidence: str | None = None) -> Finding:
        return Finding(
            rule_id=self.id,
            title=self.title,
            category=self.category,
            severity=self.severity,
            score=self.score,
            action_hint=self.action_hint,
            detector=detector,
            explain=self.explain,
            force_action=self.force_action,
            sensitive=self.sensitive,
            evidence=evidence,
        )


@dataclass(frozen=True, slots=True)
class Ruleset:
    version: int
    updated: str
    thresholds: Thresholds
    categories: Mapping[Category, CategoryInfo]
    rules: tuple[Rule, ...]
    by_id: Mapping[str, Rule]

    def select(
        self,
        *,
        detector: str | None = None,
        mvp_only: bool = True,
        enabled_only: bool = True,
    ) -> tuple[Rule, ...]:
        return tuple(
            rule
            for rule in self.rules
            if (detector is None or rule.detector == detector)
            and (not enabled_only or rule.enabled)
            and (not mvp_only or rule.mvp)
        )


def _flags(raw: object, rule_id: str) -> int:
    value = str(raw or "")
    unknown = set(value) - set(FLAG_MAP)
    if unknown:
        raise RuleError(f"{rule_id}: неизвестные флаги {sorted(unknown)}")
    flags = 0
    for char in value:
        flags |= FLAG_MAP[char]
    return flags


def _compile_patterns(rule_id: str, match: Mapping[str, Any]) -> tuple[re.Pattern[str], ...]:
    patterns = match.get("patterns")
    if not patterns:
        raise RuleError(f"{rule_id}: пустой список patterns")
    flags = _flags(match.get("flags"), rule_id)
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, flags))
        except re.error as exc:
            raise RuleError(f"{rule_id}: {pattern!r} не компилируется: {exc}") from exc
    return tuple(compiled)


def _parse_rule(raw: Mapping[str, Any]) -> Rule:
    rule_id = str(raw.get("id", ""))
    if not re.fullmatch(r"[a-z0-9_]+", rule_id):
        raise RuleError(f"некорректный id правила: {rule_id!r}")

    try:
        category = Category(raw["category"])
        severity = Severity(raw["severity"])
        action_hint = ActionHint(raw["action_hint"])
    except KeyError as exc:
        raise RuleError(f"{rule_id}: нет поля {exc.args[0]}") from exc
    except ValueError as exc:
        raise RuleError(f"{rule_id}: {exc}") from exc

    score = raw.get("score")
    if not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 100:
        raise RuleError(f"{rule_id}: score должен быть целым 0..100")
    low, high = SEVERITY_RANGES[severity]
    if not low <= score <= high:
        raise RuleError(f"{rule_id}: score {score} не попадает в {severity.value}")

    detector = str(raw.get("detector", ""))
    if detector not in KNOWN_DETECTORS:
        raise RuleError(f"{rule_id}: неизвестный детектор {detector!r}")

    match = raw.get("match")
    if not isinstance(match, dict):
        raise RuleError(f"{rule_id}: match должен быть объектом")
    kind = str(match.get("kind", ""))
    if kind not in KNOWN_KINDS:
        raise RuleError(f"{rule_id}: неизвестный kind {kind!r}")

    target = str(match.get("target", "normalized"))
    if kind == "regex" and target not in {"raw", "normalized"}:
        raise RuleError(f"{rule_id}: target должен быть raw или normalized")

    patterns = _compile_patterns(rule_id, match) if kind == "regex" else ()

    force_action = raw.get("force_action")
    if force_action not in {None, "block"}:
        raise RuleError(f"{rule_id}: force_action {force_action!r}")

    # Примеры обязательны (docs/RULES.md): по ним тесты проверяют каждое правило.
    examples = raw.get("examples")
    if not isinstance(examples, dict):
        raise RuleError(f"{rule_id}: нет examples (нужны positive и negative)")
    for key in ("positive", "negative"):
        values = examples.get(key)
        if not isinstance(values, list) or not values:
            raise RuleError(f"{rule_id}: examples.{key} должен быть непустым списком")
        if not all(isinstance(value, str) and value.strip() for value in values):
            raise RuleError(f"{rule_id}: examples.{key} содержит пустую строку или не строку")

    return Rule(
        id=rule_id,
        title=str(raw.get("title", rule_id)),
        category=category,
        detector=detector,
        severity=severity,
        score=score,
        action_hint=action_hint,
        mvp=bool(raw.get("mvp", True)),
        enabled=bool(raw.get("enabled", True)),
        explain=str(raw.get("explain", "")),
        match=MappingProxyType(dict(match)),
        examples=MappingProxyType(
            {key: tuple(values) for key, values in examples.items()},
        ),
        force_action=force_action,
        sensitive=bool(raw.get("sensitive", False)),
        patterns=patterns,
        target=target,
    )


def load_ruleset(path: str | Path | None = None) -> Ruleset:
    source = Path(path) if path is not None else DEFAULT_RULES_PATH
    data = json.loads(source.read_text(encoding="utf-8"))

    thresholds = Thresholds(
        review=int(data["thresholds"]["review"]),
        block=int(data["thresholds"]["block"]),
        max_score=int(data["thresholds"]["max_score"]),
    )
    categories = {
        Category(code): CategoryInfo(
            label=str(info.get("label", code)),
            description=str(info.get("description", "")),
        )
        for code, info in data["categories"].items()
    }

    rules = tuple(_parse_rule(raw) for raw in data["rules"])
    ids = [rule.id for rule in rules]
    duplicates = {rule_id for rule_id in ids if ids.count(rule_id) > 1}
    if duplicates:
        raise RuleError(f"дубли id: {sorted(duplicates)}")

    return Ruleset(
        version=int(data["version"]),
        updated=str(data.get("updated", "")),
        thresholds=thresholds,
        categories=MappingProxyType(categories),
        rules=rules,
        by_id=MappingProxyType({rule.id: rule for rule in rules}),
    )


def select_rules(
    ruleset: Ruleset,
    detector: str,
    *,
    mvp_only: bool = True,
    enabled_only: bool = True,
) -> Sequence[Rule]:
    return ruleset.select(detector=detector, mvp_only=mvp_only, enabled_only=enabled_only)
