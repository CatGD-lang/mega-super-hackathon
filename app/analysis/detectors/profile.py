"""Детектор профиля автора (опциональный, по умолчанию выключен).

Смотрит на имя и username автора: доля CJK/RTL-символов, слишком длинное
имя (правила `unicode_ratio` и `length` из `rules.json`), а также ссылки,
@-упоминания и спам-слова в имени (встроенные проверки). Включается через
`enabled`/`mvp` у profile-правил в `rules.json`, как и остальные детекторы.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence

from app.analysis.base import ActionHint, AnalysisInput, Category, Finding, Severity
from app.analysis.normalize import normalize_link_text, normalize_text
from app.analysis.rules import Rule

LINK_IN_NAME_RE = re.compile(
    r"(?:https?://|www\.|t\.me/|(?<!\w)@\w{3,}|\b[a-z0-9-]+\.(?:com|ru|me|org|net|io|xyz|top)\b)",
    re.IGNORECASE,
)
# Основы слов: ищутся подстрокой в нормализованном имени.
SPAM_STEMS = (
    "казино",
    "ставки",
    "заработок",
    "заработай",
    "крипт",
    "инвест",
    "порно",
    "18+",
    "casino",
    "bet",
    "porn",
    "forex",
    "crypto",
    "earn",
    "bonus",
)

LINK_RULE_ID = "profile_link_in_name"
SPAM_RULE_ID = "profile_spam_words"


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
    )


def _is_rtl(char: str) -> bool:
    return unicodedata.bidirectional(char) in {"R", "AL"}


_SET_CHECKS = {"cjk": _is_cjk, "rtl": _is_rtl}


def unicode_ratio(text: str, sets: Iterable[str]) -> float:
    """Доля символов выбранных наборов среди букв имени."""
    checks = [_SET_CHECKS[name] for name in sets if name in _SET_CHECKS]
    letters = [char for char in text if char.isalpha()]
    if not letters or not checks:
        return 0.0
    hits = sum(1 for char in letters if any(check(char) for check in checks))
    return hits / len(letters)


class ProfileDetector:
    name = "profile"

    def __init__(self, rules: Iterable[Rule], *, extra_checks: bool = True) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind not in {"unicode_ratio", "length"}]
        if invalid:
            raise ValueError(
                f"profile: правила должны быть kind=unicode_ratio или kind=length: {invalid}"
            )
        self.extra_checks = extra_checks

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        names = [value for value in (content.author_name, content.author_username) if value]
        findings: list[Finding] = []
        for rule in self.rules:
            for value in names:
                evidence = self._match_rule(rule, value)
                if evidence is not None:
                    findings.append(rule.to_finding(self.name, evidence))
                    break
        if self.extra_checks:
            findings.extend(self._extra(names))
        return tuple(findings)

    @staticmethod
    def _match_rule(rule: Rule, value: str) -> str | None:
        if rule.kind == "length":
            limit = int(rule.match.get("max", 40))
            if len(value) > limit:
                return f"длина {len(value)} > {limit}"
            return None
        sets = tuple(rule.match.get("sets", ()))
        min_ratio = float(rule.match.get("min_ratio", 0.5))
        ratio = unicode_ratio(value, sets)
        if ratio >= min_ratio and ratio > 0:
            return f"{value[:40]} ({ratio:.0%})"
        return None

    def _extra(self, names: Sequence[str]) -> list[Finding]:
        findings: list[Finding] = []
        for value in names:
            if LINK_IN_NAME_RE.search(normalize_link_text(value)):
                findings.append(
                    self._finding(
                        LINK_RULE_ID,
                        "Ссылка или @ в имени",
                        20,
                        Severity.LOW,
                        "В имени или username автора есть ссылка или упоминание.",
                        value[:40],
                    )
                )
                break
        for value in names:
            normalized = normalize_text(value)
            stem = next((s for s in SPAM_STEMS if s in normalized), None)
            if stem:
                findings.append(
                    self._finding(
                        SPAM_RULE_ID,
                        "Спам-слова в имени",
                        15,
                        Severity.LOW,
                        "В имени или username автора есть типичные спам-слова.",
                        stem,
                    )
                )
                break
        return findings

    def _finding(
        self, rule_id: str, title: str, score: int, severity: Severity, explain: str, evidence: str
    ) -> Finding:
        return Finding(
            rule_id=rule_id,
            title=title,
            category=Category.SUSPICIOUS,
            severity=severity,
            score=score,
            action_hint=ActionHint.CONTRIBUTE,
            detector=self.name,
            explain=explain,
            evidence=evidence,
        )
