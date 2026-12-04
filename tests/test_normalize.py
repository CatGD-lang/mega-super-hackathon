"""Нормализация: обфускация не должна обходить правила."""

from __future__ import annotations

import pytest

from app.analysis.normalize import has_obfuscation, normalize_link_text, normalize_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ВСТУПАЙ", "вступай"),
        ("вcтупaй", "вступай"),
        ("у6ей", "убей"),
        ("у б е й", "убей"),
        ("ууубий", "убий"),
        ("  Убей   его ", "убей его"),
        ("t3l3gram", "telegram"),
        ("tеlеgram", "telegram"),
        ("при\u200bвет", "привет"),
        ("ｔ．ｍｅ", "t.me"),
        ("", ""),
    ],
)
def test_normalize_text(raw: str, expected: str) -> None:
    assert normalize_text(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("t . me / +AbCdEf", "t.me/+abcdef"),
        ("hxxps://t[.]me/+AbCdEf", "https://t.me/+abcdef"),
        ("t(.)me/+AbCdEf", "t.me/+abcdef"),
        ("t．me", "t.me"),
        ("t.ме", "t.me"),
    ],
)
def test_normalize_link_text(raw: str, expected: str) -> None:
    assert normalize_link_text(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "t . me / +AbCdEf",
        "hxxps://t[.]me/+AbCdEf",
        "t(.)me/+AbCdEf",
        "при\u200bвет",
        "tеlegram",
        "t3l3gram",
    ],
)
def test_obfuscation_detected(raw: str) -> None:
    assert has_obfuscation(raw) is True


@pytest.mark.parametrize(
    "raw",
    [
        "t.me/durov",
        "обычный текст без ссылок",
        "https://example.com/page",
        "version 2.0",
        "",
    ],
)
def test_clean_text_is_not_obfuscated(raw: str) -> None:
    assert has_obfuscation(raw) is False


def test_normalize_does_not_break_plain_english() -> None:
    assert normalize_text("Telegram channel") == "telegram channel"


def test_normalize_joins_spaced_letters_only_for_words() -> None:
    assert normalize_text("я и ты") == "я и ты"
    assert normalize_text("в с е м") == "всем"
