"""В упражнениях нет настоящих токенов, личных данных и рабочих ссылок."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from trainer.generate import OUTPUT_PATH, sanitize
from trainer.leaks import find_leaks

ROOT = Path(__file__).resolve().parent.parent
TRAINER_DIR = ROOT / "trainer"

TOKEN_RE = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{35}")
PHONE_RE = re.compile(r"(?:\+7|\b8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}\b")
EMAIL_RE = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")


@pytest.fixture(scope="module")
def document() -> dict:
    return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))


def _all_strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [s for item in value for s in _all_strings(item)]
    if isinstance(value, dict):
        return [s for item in value.values() for s in _all_strings(item)]
    return []


def test_no_tokens_phones_or_foreign_emails_anywhere(document) -> None:
    """Сканируем все строки файла, не только сообщения: объяснения тоже цитируют текст."""
    for text in _all_strings(document):
        assert not TOKEN_RE.search(text), text
        assert not PHONE_RE.search(text), text
        for match in EMAIL_RE.finditer(text):
            domain = match.group(1).lower()
            assert domain in {"example.com", "example.org", "example.net"} or domain.endswith(
                (".example", ".test", ".invalid")
            ), text


def test_scanner_finds_nothing_in_exercises(document) -> None:
    for exercise in document["exercises"]:
        for text in [exercise["message"], exercise["explanation"]]:
            assert find_leaks(text) == [], (exercise["id"], text)
        for rule in exercise["rules"]:
            assert find_leaks(rule["evidence"] or "") == [], (exercise["id"], rule)


def test_invite_links_are_invalid_placeholders(document) -> None:
    invite_re = re.compile(r"(?:\+\s*|joinchat/|invite=)([A-Za-z0-9_-]{4,})")
    for exercise in document["exercises"]:
        for code in invite_re.findall(exercise["message"]):
            assert code.startswith("EXAMPLE"), exercise["id"]


def test_static_files_have_no_secrets() -> None:
    for path in (TRAINER_DIR / "static").iterdir():
        text = path.read_text(encoding="utf-8")
        assert not TOKEN_RE.search(text), path.name
        assert not PHONE_RE.search(text), path.name


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("токен 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1", "bot_token"),
        ("звони +7 912 345 67 89", "phone"),
        ("звони 8 (912) 345-67-89", "phone"),
        ("паспорт 4510 123456", "passport"),
        ("ИНН 123456789012", "inn"),
        ("пиши ivan.petrov@gmail.com", "email:gmail.com"),
        ("пиши @real_person_1", "mention:real_person_1"),
        ("заходи t.me/+AbCdEfGhIj12", "telegram_invite:AbCdEfGhIj12"),
        ("заходи t[.]me/+AbCdEfGhIj12", "telegram_invite:AbCdEfGhIj12"),
        ("заходи t . me / + AbCdEfGhIj12", "telegram_invite:AbCdEfGhIj12"),
        ("https://t.me/joinchat/AAAAAEhxYz9kQ1wXyZ", "telegram_invite:AAAAAEhxYz9kQ1wXyZ"),
        ("tg://join?invite=AbCdEf123456", "telegram_invite:AbCdEf123456"),
        ("t.me/some_channel", "telegram_name:some_channel"),
        ("https://pornhub.com/video/1", "host:pornhub.com"),
        ("https://youtu.be/dQw4w9WgXcQ", "host:youtu.be"),
        # Живые ресурсы недопустимы даже безобидные: ссылка не должна никуда вести.
        ("t.me/durov", "telegram_name:durov"),
        ("t.me/recruit_example/42", "telegram_name:recruit_example"),
        ("https://docs.python.org/3/", "host:docs.python.org"),
        ("карта 4276 1234 5678 9012", "card"),
        ("http://192.168.1.10/login", "ip:192.168.1.10"),
        ("пиши @example_user", "mention:example_user"),
    ],
)
def test_scanner_detects_leaks(text: str, kind: str) -> None:
    assert kind in find_leaks(text)


@pytest.mark.parametrize(
    "text",
    [
        "t.me/+EXAMPLE000000",
        "hxxps://t[.]me/+EXAMPLE000000",
        "t.me/example_channel_name_too_long_to_exist",
        "@example_user_name_too_long_to_exist",
        "https://docs.python.example/3/",
        "http://192.0.2.10/login",
        "телефон +7 XXX XXX XX XX, паспорт XXXX XXXXXX",
        "student@example.com",
        "lk[.]college[.]example",
        "Завтра в 10:00 пара, звоните в деканат",
        "Кто пойдёт на футбол вечером? Счёт 2:1.",
    ],
)
def test_scanner_accepts_harmless_text(text: str) -> None:
    assert find_leaks(text) == []


def test_sanitize_replaces_live_links_and_personal_data() -> None:
    cleaned = sanitize(
        "Доки https://docs.python.org/3/library/asyncio.html, канал t.me/durov, @some_user, "
        "почта ivan@gmail.com, тел. +7 912 345 67 89, паспорт 4510 123456, карта 4276123456789012"
    )
    assert "asyncio.html" in cleaned  # путь не принимается за домен
    for real in ("python.org", "durov", "some_user", "gmail", "912", "4510", "4276"):
        assert real not in cleaned, real
    assert find_leaks(cleaned) == []


def test_sanitize_replaces_real_looking_invite_codes() -> None:
    cleaned = sanitize("заходи t . me / + AbCdEfGhIj12 и tg://join?invite=AbCdEf123456")
    assert "AbCdEf" not in cleaned
    assert cleaned.count("EXAMPLE") == 2
    assert find_leaks(cleaned) == []
