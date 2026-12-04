"""Детектор правил с регэкспами.

Правило решает, к какому тексту применять паттерн: `raw` (исходное
сообщение) или `normalized` (после normalize.py). Срабатывает первое
совпадение, чтобы одно правило не давало несколько `Finding`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from app.analysis.base import AnalysisInput, Finding
from app.analysis.normalize import normalize_text
from app.analysis.rules import Rule

EVIDENCE_LIMIT = 160


class KeywordsDetector:
    name = "keywords"

    def __init__(self, rules: Iterable[Rule]) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind != "regex"]
        if invalid:
            raise ValueError(f"keywords: правила без regex: {invalid}")

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        normalized = content.normalized or normalize_text(content.text)
        findings: list[Finding] = []

        for rule in self.rules:
            source = content.text if rule.target == "raw" else normalized
            for pattern in rule.patterns:
                match = pattern.search(source)
                if match is None:
                    continue
                evidence = " ".join(match.group(0).split())[:EVIDENCE_LIMIT]
                findings.append(rule.to_finding(self.name, evidence or None))
                break

        return tuple(findings)
