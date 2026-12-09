"""Детектор упоминаний (@username) и репостов каналов.

Работает на уже извлечённых ссылках (LinkExtraction), сущностях сообщения
и самом тексте. Проверяет username против deny-списков.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from app.analysis.base import AnalysisInput, Finding
from app.analysis.links import LinkKind
from app.analysis.rules import Rule

# @username в тексте. Telegram размечает упоминание сущностью `mention`, но
# текст проверяется и без неё (/check, офлайн-прогоны): вердикт не должен
# зависеть от того, пришли ли сущности. Перед «@» не должно быть символов
# адреса почты (user@host); имя заканчивается на первом символе вне [A-Za-z0-9_].
MENTION_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_]+)")


def _entity_text(text: str, offset: int, length: int) -> str | None:
    """Фрагмент текста по сущности Telegram.

    `offset` и `length` считаются в UTF-16 code units: эмодзи перед
    упоминанием занимает две единицы, и срез по индексам `str` съехал бы.
    """
    if offset < 0 or length <= 0:
        return None
    encoded = text.encode("utf-16-le")
    end = (offset + length) * 2
    if end > len(encoded):
        return None
    return encoded[offset * 2 : end].decode("utf-16-le", errors="ignore")


def _mentioned(content: AnalysisInput) -> list[str]:
    """Имена из сущностей `mention` и из текста, без повторов (регистр не важен)."""
    text = content.text or ""
    names: list[str] = []
    for entity in content.entities:
        if entity.get("type") != "mention":
            continue
        fragment = _entity_text(text, int(entity.get("offset", 0)), int(entity.get("length", 0)))
        if fragment:
            names.append(fragment.lstrip("@"))
    names.extend(match.group(1) for match in MENTION_RE.finditer(text))

    unique: dict[str, str] = {}
    for name in names:
        if name:
            unique.setdefault(name.lower(), name)
    return list(unique.values())


class MentionsDetector:
    name = "mentions"

    def __init__(self, rules: Iterable[Rule]) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind not in {"mention", "repost"}]
        if invalid:
            raise ValueError(
                f"mentions: правила должны быть kind=mention или kind=repost: {invalid}"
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

        # 2. @username: сущности `mention` (MessageEntity) и сам текст
        for mentioned in _mentioned(content):
            for rule in self.rules:
                if rule.kind != "mention":
                    continue
                target_set = {u.lower() for u in rule.match.get("usernames", [])}
                if mentioned.lower() in target_set:
                    findings.append(rule.to_finding(self.name, f"@{mentioned}"))
                    break

        # Одно и то же имя ссылкой t.me/... и через @ даёт одинаковую находку.
        return tuple(dict.fromkeys(findings))
