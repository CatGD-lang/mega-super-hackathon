"""Детектор упоминаний (@username) и репостов каналов.

Работает на уже извлечённых ссылках (LinkExtraction) и сущностях сообщения.
Проверяет username против deny-списков.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from app.analysis.base import AnalysisInput, Finding
from app.analysis.links import LinkKind
from app.analysis.rules import Rule


class MentionsDetector:
    name = "mentions"

    def __init__(self, rules: Iterable[Rule]) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind not in {"mention", "repost"}]
        if invalid:
            raise ValueError(
                "mentions: правила должны быть kind=mention или kind=repost: " f"{invalid}"
            )

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        findings: list[Finding] = []

        # 1. Извлечённые ссылки-упоминания (LinkExtraction)
        if content.links:
            for link in content.links.links:
                username = link.username
                if not username:
                    continue

                for rule in self.rules:
                    match = rule.match
                    target_set = {u.lower() for u in match.get("usernames", [])}
                    if not target_set or username.lower() not in target_set:
                        continue

                    # kind=mention срабатывает только на MENTION
                    if rule.kind == "mention" and link.kind is not LinkKind.MENTION:
                        continue
                    # kind=repost срабатывает только на MESSAGE_LINK
                    if rule.kind == "repost" and link.kind is not LinkKind.MESSAGE_LINK:
                        continue

                    evidence = f"@{username}"
                    if link.kind is LinkKind.MESSAGE_LINK and link.message_id:
                        evidence += f"/{link.message_id}"
                    findings.append(rule.to_finding(self.name, evidence))

        # 2. Сущности сообщения (MessageEntity) — @username в тексте
        if content.entities:
            for entity in content.entities:
                if entity.get("type") != "mention":
                    continue
                offset = entity.get("offset", 0)
                length = entity.get("length", 0)
                if content.text and offset + length <= len(content.text):
                    mentioned = content.text[offset : offset + length].lstrip("@")
                    if not mentioned:
                        continue
                    for rule in self.rules:
                        if rule.kind != "mention":
                            continue
                        match = rule.match
                        target_set = {u.lower() for u in match.get("usernames", [])}
                        if mentioned.lower() in target_set:
                            findings.append(rule.to_finding(self.name, f"@{mentioned}"))
                            break

        return tuple(findings)