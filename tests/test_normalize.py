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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("t.me/+ AbCdEf", "t.me/+abcdef"),
        ("t . me / + AbCdEf", "t.me/+abcdef"),
        ("t .me/+ WwEeRrTt6655", "t.me/+wweerrtt6655"),
        ("t。me/+AbCdEf", "t.me/+abcdef"),
        ("t｡me/+AbCdEf", "t.me/+abcdef"),
    ],
)
def test_normalize_link_text_invite_obfuscations(raw: str, expected: str) -> None:
    assert normalize_link_text(raw) == expected


def test_normalize_link_text_keeps_invite_hash_case() -> None:
    assert normalize_link_text("t.me/+ AbCd", casefold=False) == "t.me/+AbCd"


def test_normalize_link_text_does_not_glue_plus_elsewhere() -> None:
    assert normalize_link_text("example.com/ + 3") == "example.com/+ 3"


def test_ideographic_dot_is_obfuscation() -> None:
    assert has_obfuscation("t。me/+AbCdEf") is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("у-б-е-й", "убей"),
        ("у.б.е.й", "убей"),
        ("у_б_е_й", "убей"),
        ("в*с*е*м", "всем"),
        ("в с т у п а й   в   и г и л", "вступай в игил"),
    ],
)
def test_normalize_joins_separated_letters(raw: str, expected: str) -> None:
    assert normalize_text(raw) == expected


@pytest.mark.parametrize("raw", ["кто-то пришёл", "т.е. так", "по-русски", "10.05.2026"])
def test_separated_letters_do_not_touch_normal_text(raw: str) -> None:
    assert normalize_text(raw) == raw


def test_normalize_does_not_break_plain_english() -> None:
    assert normalize_text("Telegram channel") == "telegram channel"


def test_leet_decode_does_not_eat_numbers() -> None:
    """Одиночная цифра декодируется только между буквами: «x10» не станет «xlo»."""
    assert normalize_text("x10") == "x10"
    assert normalize_text("у6ей23") == "убей23"
    assert normalize_text("Билет 10 на поезд") == "билет 10 на поезд"


def test_normalize_link_text_glues_letters_of_the_domain() -> None:
    """Разрядка внутри домена: «t . m e / + AbCd» — по-прежнему инвайт."""
    assert normalize_link_text("t . m e / + AbCd") == "t.me/+abcd"
    assert normalize_link_text("t . m e/+AbCd") == "t.me/+abcd"


def test_normalize_joins_spaced_letters_only_for_words() -> None:
    assert normalize_text("я и ты") == "я и ты"
    assert normalize_text("в с е м") == "всем"
