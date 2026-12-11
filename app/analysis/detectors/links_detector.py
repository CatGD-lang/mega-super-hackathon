"""Детектор ссылок: проверка извлечённых ссылок против правил.

Работает с уже извлечёнными ссылками (`LinkExtraction`) и проверяет
каждый `Link` против соответствующего правила. Для правил `deny_list`
и `repost` дополнительно используются списки из `data/`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from app.analysis.base import AnalysisInput, Finding
from app.analysis.links import Link, LinkExtraction, LinkKind
from app.analysis.lists import LinkLists, forward_source, load_link_lists
from app.analysis.rules import Rule

EVIDENCE_LIMIT = 160


def _targets(rule: Rule) -> frozenset[str]:
    """Username из `match.usernames`; пустой набор означает «любой»."""
    raw = rule.match.get("usernames") or ()
    return frozenset(str(username).lower() for username in raw)


class LinksDetector:
    name = "links"

    def __init__(self, rules: Iterable[Rule], *, lists: LinkLists | None = None) -> None:
        self.rules = tuple(rules)
        invalid = [rule.id for rule in self.rules if rule.kind not in LINK_KINDS]
        if invalid:
            raise ValueError(f"links: неизвестные kind: {invalid}")
        self.lists = lists or load_link_lists()

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        extraction = content.links
        links = extraction.links if extraction else ()
        if not links and not content.forwarded:
            return ()

        findings: list[Finding] = []
        for rule in self.rules:
            kind = rule.kind

            if kind == "invite":
                findings.extend(self._check_invite(links, rule))
            elif kind == "mention":
                findings.extend(self._check_mention(links, rule))
            elif kind == "message_link":
                findings.extend(self._check_message_link(links, rule))
            elif kind == "repost":
                findings.extend(self._check_repost(content, rule))
            elif kind == "shortener":
                findings.extend(self._check_shortener(links, rule))
            elif kind == "obfuscated":
                findings.extend(self._check_obfuscated(extraction, rule))
            elif kind == "ip":
                findings.extend(self._check_ip(links, rule))
            elif kind == "email":
                findings.extend(self._check_email(links, rule))
            elif kind == "deny_list":
                findings.extend(self._check_deny_list(links, rule))

        return tuple(findings)

    def _check_invite(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        return [
            rule.to_finding(self.name, f"invite:{link.invite_hash}")
            for link in links
            if link.kind is LinkKind.INVITE and not self.lists.is_allowed_link(link)
        ]

    def _check_mention(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        targets = _targets(rule)
        results: list[Finding] = []
        for link in links:
            if link.kind is not LinkKind.MENTION or not link.username:
                continue
            if self.lists.is_allowed_link(link):
                continue
            if targets and link.username.lower() not in targets:
                continue
            results.append(rule.to_finding(self.name, f"@{link.username}"))
        return results

    def _check_message_link(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        results: list[Finding] = []
        for link in links:
            if link.kind is not LinkKind.MESSAGE_LINK:
                continue
            if self.lists.is_allowed_link(link):
                continue
            if link.username:
                evidence = f"t.me/{link.username}"
                if link.message_id:
                    evidence += f"/{link.message_id}"
            else:
                evidence = link.normalized
            results.append(rule.to_finding(self.name, evidence[:EVIDENCE_LIMIT]))
        return results

    def _check_repost(self, content: AnalysisInput, rule: Rule) -> list[Finding]:
        if not content.forwarded or not content.forwarded.get("forward_from_chat"):
            return []

        username, title = forward_source(content.forwarded)
        if not username and not title:
            return []

        targets = _targets(rule)
        if targets and (not username or username.lower() not in targets):
            return []
        if self.lists.is_allowed_channel(username, title):
            return []

        evidence = f"forward:@{username}" if username else f"forward:{title}"
        return [rule.to_finding(self.name, evidence[:EVIDENCE_LIMIT])]

    def _check_shortener(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        return [
            rule.to_finding(self.name, f"shortener:{link.domain}")
            for link in links
            if link.kind is LinkKind.URL
            and link.is_shortener
            and not self.lists.is_allowed_link(link)
        ]

    def _check_obfuscated(self, extraction: LinkExtraction | None, rule: Rule) -> list[Finding]:
        """Обфускация — самодостаточный сигнал.

        Раньше требовалась хотя бы одна разобранная ссылка, поэтому
        «t . m e / +AbCd» (разрядка, которую не удалось склеить) не давала
        ни одной находки и проходила как чистое сообщение.
        """
        if extraction is None or not extraction.obfuscated:
            return []
        evidence = extraction.links[0].normalized[:50] if extraction.links else "obfuscated"
        return [rule.to_finding(self.name, f"obfuscated:{evidence}")]

    def _check_ip(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        return [
            rule.to_finding(self.name, f"ip:{link.domain}")
            for link in links
            if link.kind is LinkKind.IP and not self.lists.is_allowed_link(link)
        ]

    def _check_email(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        return [
            rule.to_finding(self.name, f"email:{link.normalized}")
            for link in links
            if link.kind is LinkKind.EMAIL and not self.lists.is_allowed_link(link)
        ]

    def _check_deny_list(self, links: tuple[Link, ...], rule: Rule) -> list[Finding]:
        for link in links:
            if self.lists.is_denied_link(link):
                return [rule.to_finding(self.name, f"deny:{link.normalized}")]
        return []


# Допустимые kind для links-детектора
LINK_KINDS = frozenset(
    {
        "invite",
        "mention",
        "message_link",
        "repost",
        "shortener",
        "obfuscated",
        "ip",
        "email",
        "deny_list",
    }
)
