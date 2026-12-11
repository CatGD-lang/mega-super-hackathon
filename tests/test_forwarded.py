"""Детектор пересланных сообщений: проверка forward_origin против deny/allow."""

from __future__ import annotations

from app.analysis.base import AnalysisInput
from app.analysis.detectors.forwarded import ForwardedDetector
from app.analysis.lists import LinkLists
from app.analysis.rules import load_ruleset

RULESET = load_ruleset()
FORWARDED_RULES = RULESET.select(detector="forwarded")


def test_ruleset_has_forwarded_rules() -> None:
    assert FORWARDED_RULES
    assert all(rule.detector == "forwarded" for rule in FORWARDED_RULES)


def test_forward_from_chat_deny_by_username() -> None:
    detector = ForwardedDetector(FORWARDED_RULES)
    content = AnalysisInput(
        text="some text",
        forwarded={
            "forward_from_chat": {
                "id": -100123456,
                "username": "recruit_example",
                "title": "Recruitment Channel",
            }
        },
    )
    findings = detector.detect(content)
    assert any(f.rule_id == "forward_deny" for f in findings)


def test_forward_from_chat_allow() -> None:
    detector = ForwardedDetector(FORWARDED_RULES)
    content = AnalysisInput(
        text="some text",
        forwarded={
            "forward_from_chat": {"id": -100999999, "username": "telegram", "title": "Telegram"}
        },
    )
    findings = detector.detect(content)
    assert all(f.rule_id != "forward_deny" for f in findings)


def test_allow_list_has_priority_over_deny_list() -> None:
    lists = LinkLists(
        deny_channels=frozenset({"recruit_example"}),
        allow_channels=frozenset({"recruit_example"}),
    )
    detector = ForwardedDetector(FORWARDED_RULES, lists=lists)
    content = AnalysisInput(
        text="some text",
        forwarded={"forward_from_chat": {"id": -100123, "username": "recruit_example"}},
    )
    assert detector.detect(content) == ()


def test_allowed_channel_title_matches_whole_value() -> None:
    """Заголовок сравнивается целиком: «Telegram» ≠ «Telegram News»."""
    lists = LinkLists(allow_channels=frozenset({"telegram"}))

    assert lists.is_allowed_channel(title="Telegram")
    assert lists.is_allowed_channel(title="  TELEGRAM  ")
    assert not lists.is_allowed_channel(title="Telegram News")
    assert not lists.is_allowed_channel(title="Telegram Recruitment")


def test_allowed_channel_username_has_priority_over_title() -> None:
    lists = LinkLists(allow_channels=frozenset({"telegram"}))

    assert lists.is_allowed_channel(username="Telegram", title="Telegram News")
    assert not lists.is_allowed_channel(title="Telegram News")


def test_forward_from_user_deny_by_id() -> None:
    # Правило forward_deny проверяет chat_ids/usernames от forward_from_chat
    # и usernames от forward_from
    detector = ForwardedDetector(FORWARDED_RULES)
    content = AnalysisInput(
        text="some text",
        forwarded={"forward_from": {"id": 123456789, "username": "recruit_example"}},
    )
    findings = detector.detect(content)
    assert any(f.rule_id == "forward_deny" for f in findings)


def test_no_forwarded_no_findings() -> None:
    detector = ForwardedDetector(FORWARDED_RULES)
    content = AnalysisInput(text="regular message")
    findings = detector.detect(content)
    assert len(findings) == 0


def test_forward_sender_name_hidden() -> None:
    # forward_sender_name используется, когда отправитель скрыл аккаунт
    # текущее правило не имеет sender_name_keywords, но проверим что не падает
    detector = ForwardedDetector(FORWARDED_RULES)
    content = AnalysisInput(
        text="some text",
        forwarded={"forward_sender_name": "Anonymous User"},
    )
    findings = detector.detect(content)
    # Правило forward_deny не сработает (нет chat_ids/usernames)
    assert all(f.rule_id != "forward_deny" for f in findings)
