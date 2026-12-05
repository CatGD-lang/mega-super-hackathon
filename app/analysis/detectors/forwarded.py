"""Детектор пересланных сообщений.

Проверяет источник пересылки (`forward_from_chat`, `forward_from`,
`forward_sender_name`) против чёрного списка из `links_deny.json`.
Не требует доступа к API — работает с полями `Message`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from app.analysis.base import AnalysisInput, Finding
from app.analysis.lists import LinkLists, forward_source, load_link_lists
from app.analysis.rules import Rule


class ForwardedDetector:
    name = "forwarded"

    def __init__(self, rules: Iterable[Rule], *, lists: LinkLists | None = None) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind != "deny_source"]
        if invalid:
            raise ValueError(f"forwarded: правила без kind=deny_source: {invalid}")
        self.lists = lists or load_link_lists()

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        username, title = forward_source(content.forwarded)
        if not username and not title:
            return ()
        if not self.lists.is_denied_channel(username, title):
            return ()

        evidence = f"username={username}" if username else f"title={title}"
        return tuple(rule.to_finding(self.name, evidence) for rule in self.rules)
