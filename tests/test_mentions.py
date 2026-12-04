"""Детектор упоминаний и репостов: проверка @username и t.me/channel/msg."""

from __future__ import annotations

from app.analysis.base import AnalysisInput
from app.analysis.detectors.mentions import MentionsDetector
from app.analysis.links import Link, LinkExtraction, LinkKind
from app.analysis.rules import load_ruleset

RULESET = load_ruleset()
MENTIONS_RULES = RULESET.select(detector="mentions")


def test_ruleset_has_mentions_rules() -> None:
    assert MENTIONS_RULES
    assert all(rule.detector == "mentions" for rule in MENTIONS_RULES)


def test_mention_deny_via_link() -> None:
    """Проверка через извлечённую ссылку (LinkExtraction)."""
    detector = MentionsDetector(MENTIONS_RULES)
    links = LinkExtraction(
        links=(
            Link(
                kind=LinkKind.MENTION,
                normalized="t.me/recruit_example",
                username="recruit_example",
            ),
        ),
        obfuscated=False,
    )
    content = AnalysisInput(text="@recruit_example", links=links)
    findings = detector.detect(content)
    assert any(f.rule_id == "mention_deny" for f in findings)


def test_mention_deny_via_entity() -> None:
    """Проверка через MessageEntity (сущность в тексте)."""
    detector = MentionsDetector(MENTIONS_RULES)
    content = AnalysisInput(
        text="Посмотри @recruit_example",
        entities=[{"type": "mention", "offset": 9, "length": 16}],  # @recruit_example
    )
    findings = detector.detect(content)
    assert any(f.rule_id == "mention_deny" for f in findings)


def test_mention_allow() -> None:
    detector = MentionsDetector(MENTIONS_RULES)
    links = LinkExtraction(
        links=(
            Link(kind=LinkKind.MENTION, normalized="t.me/durov", username="durov"),
        ),
        obfuscated=False,
    )
    content = AnalysisInput(text="@durov", links=links)
    findings = detector.detect(content)
    assert all(f.rule_id != "mention_deny" for f in findings)


def test_repost_deny_via_link() -> None:
    detector = MentionsDetector(MENTIONS_RULES)
    links = LinkExtraction(
        links=(
            Link(
                kind=LinkKind.MESSAGE_LINK,
                normalized="t.me/recruit_example/42",
                username="recruit_example",
                message_id=42,
            ),
        ),
        obfuscated=False,
    )
    content = AnalysisInput(text="t.me/recruit_example/42", links=links)
    findings = detector.detect(content)
    assert any(f.rule_id == "repost_deny" for f in findings)


def test_repost_allow() -> None:
    detector = MentionsDetector(MENTIONS_RULES)
    links = LinkExtraction(
        links=(
            Link(
                kind=LinkKind.MESSAGE_LINK,
                normalized="t.me/durov/123",
                username="durov",
                message_id=123,
            ),
        ),
        obfuscated=False,
    )
    content = AnalysisInput(text="t.me/durov/123", links=links)
    findings = detector.detect(content)
    assert all(f.rule_id != "repost_deny" for f in findings)


def test_no_links_no_findings() -> None:
    detector = MentionsDetector(MENTIONS_RULES)
    content = AnalysisInput(text="regular message")
    findings = detector.detect(content)
    assert len(findings) == 0


def test_message_link_not_trigger_mention_rule() -> None:
    """MESSAGE_LINK не должен срабатывать на правиле kind=mention."""
    detector = MentionsDetector([r for r in MENTIONS_RULES if r.id == "mention_deny"])
    links = LinkExtraction(
        links=(
            Link(
                kind=LinkKind.MESSAGE_LINK,
                normalized="t.me/recruit_example/42",
                username="recruit_example",
                message_id=42,
            ),
        ),
        obfuscated=False,
    )
    content = AnalysisInput(text="t.me/recruit_example/42", links=links)
    findings = detector.detect(content)
    # mention_deny проверяет только MENTION, не MESSAGE_LINK
    assert all(f.rule_id != "mention_deny" for f in findings)