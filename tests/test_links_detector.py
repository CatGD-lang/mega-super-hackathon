"""Детектор ссылок: все поддерживаемые `match.kind`."""

from __future__ import annotations

from app.analysis.base import AnalysisInput
from app.analysis.detectors.links_detector import LinksDetector
from app.analysis.links import extract_links
from app.analysis.lists import LinkLists
from app.analysis.rules import load_ruleset

RULESET = load_ruleset()
LINK_RULES = RULESET.select(detector="links")


def detect(
    text: str,
    *,
    urls: tuple[str, ...] = (),
    forwarded: dict | None = None,
) -> list[str]:
    content = AnalysisInput(
        text=text,
        urls=urls,
        links=extract_links(text, urls),
        forwarded=forwarded,
    )
    findings = LinksDetector(LINK_RULES).detect(content)
    return [finding.rule_id for finding in findings]


def test_ruleset_has_links_rules() -> None:
    assert LINK_RULES


def test_invite_link_triggers() -> None:
    assert "recr_invite_link" in detect("Вступайте t.me/+AbCdEfGhIj")


def test_public_mention_triggers_without_explicit_usernames() -> None:
    assert "link_mention" in detect("Наш канал t.me/somechannel")


def test_private_message_link_triggers() -> None:
    assert "link_message" in detect("t.me/c/123456789/42")


def test_private_message_link_evidence_is_not_duplicated() -> None:
    text = "t.me/c/123456789/42"
    content = AnalysisInput(text=text, links=extract_links(text))
    finding = next(
        finding
        for finding in LinksDetector(LINK_RULES).detect(content)
        if finding.rule_id == "link_message"
    )
    assert finding.evidence == text


def test_shortener_triggers() -> None:
    assert "link_shortener" in detect("https://bit.ly/abc123")


def test_obfuscated_link_triggers() -> None:
    assert "link_obfuscated" in detect("t . me / +AbCdEf")


def test_obfuscated_word_without_link_is_ignored() -> None:
    assert "link_obfuscated" not in detect("Пeрeходи в нaш чaт")


def test_ip_and_email_trigger() -> None:
    assert "link_ip" in detect("http://192.168.1.10/login")
    assert "link_email" in detect("пишите на job@example.com")


def test_deny_list_blocks_known_channel() -> None:
    assert "link_deny" in detect("t.me/recruit_example")


def test_allow_list_wins_over_deny_list() -> None:
    ids = detect("t.me/telegram")
    assert "link_deny" not in ids
    assert "link_mention" not in ids


def test_allow_list_has_priority_over_deny_list() -> None:
    lists = LinkLists(
        deny_channels=frozenset({"example"}),
        allow_channels=frozenset({"example"}),
    )
    text = "t.me/example"
    content = AnalysisInput(text=text, links=extract_links(text))
    ids = [finding.rule_id for finding in LinksDetector(LINK_RULES, lists=lists).detect(content)]
    assert "link_deny" not in ids
    assert "link_mention" not in ids


def test_deny_domain_blocks_link() -> None:
    lists = LinkLists(deny_domains=frozenset({"evil.test"}))
    text = "https://evil.test/login"
    content = AnalysisInput(text=text, links=extract_links(text))
    ids = [finding.rule_id for finding in LinksDetector(LINK_RULES, lists=lists).detect(content)]
    assert "link_deny" in ids


def test_default_deny_list_blocks_adult_domain() -> None:
    # Домен из links_deny.json: демо-сценарий со «взрослой» ссылкой.
    assert "link_deny" in detect("https://pornhub.org/")


def test_bare_domain_without_scheme_triggers_deny_list() -> None:
    assert "link_deny" in detect("Заходи на pornhub.com")


def test_deny_domain_matches_subdomain() -> None:
    lists = LinkLists(deny_domains=frozenset({"pornhub.org"}))
    text = "https://www.pornhub.org/watch?v=1"
    content = AnalysisInput(text=text, links=extract_links(text))
    ids = [finding.rule_id for finding in LinksDetector(LINK_RULES, lists=lists).detect(content)]
    assert "link_deny" in ids


def test_allow_domain_wins_over_deny_domain() -> None:
    lists = LinkLists(
        deny_domains=frozenset({"evil.test"}),
        allow_domains=frozenset({"evil.test"}),
    )
    content = AnalysisInput(text="https://evil.test", links=extract_links("https://evil.test"))
    ids = [finding.rule_id for finding in LinksDetector(LINK_RULES, lists=lists).detect(content)]
    assert "link_deny" not in ids


def test_repost_from_channel_triggers() -> None:
    forwarded = {"forward_from_chat": {"id": -100123, "username": "somechannel"}}
    assert "link_repost" in detect("...", forwarded=forwarded)


def test_repost_from_allowed_channel_is_ignored() -> None:
    forwarded = {"forward_from_chat": {"id": -100123, "username": "telegram"}}
    assert "link_repost" not in detect("...", forwarded=forwarded)


def test_forward_from_user_is_not_channel_repost() -> None:
    forwarded = {"forward_from": {"id": 123, "username": "someuser"}}
    assert "link_repost" not in detect("...", forwarded=forwarded)


def test_clean_message_has_no_findings() -> None:
    assert detect("Привет, как дела?") == []
