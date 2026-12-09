"""Сканер утечек для учебных примеров.

В упражнениях допускаются только заведомо недействительные данные:
токены ботов, телефоны, паспорта, e-mail на зарезервированных доменах,
ссылки-приглашения с кодом `EXAMPLE...`, упоминания с `example` в имени.
Сканер используется и генератором (отбрасывает небезопасные тексты),
и тестами (проверяют итоговый exercises.json).
"""

from __future__ import annotations

import re

INVALID_PREFIX = "example"

BOT_TOKEN_RE = re.compile(r"(?<!\d)\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")
PHONE_RE = re.compile(r"(?<![\w+])(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")
PASSPORT_RE = re.compile(r"(?<!\d)\d{4}\s\d{6}(?!\d)")
INN_RE = re.compile(r"ИНН\s*\d{10,12}", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
MENTION_RE = re.compile(r"(?<![\w.])@([A-Za-z][\w]{4,31})")

# Сначала снимаем маскировку, чтобы увидеть ссылку такой, какой её увидит читатель.
_DEFANG_BRACKETS_RE = re.compile(r"[\[(]\.[\])]|[。｡]")
_DEFANG_HXXP_RE = re.compile(r"hxxp", re.IGNORECASE)
_DEFANG_TME_RE = re.compile(r"\b(t|telegram)\s*\.\s*me\b", re.IGNORECASE)
_DEFANG_PLUS_RE = re.compile(r"(t\.me|telegram\.me)\s*/\s*\+\s*", re.IGNORECASE)

HOST_RE = re.compile(r"(?<![\w@.-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,})(?![\w-])")
TELEGRAM_RE = re.compile(
    r"(?:t\.me|telegram\.me)/(\+?)([\w-]+)(?:/([\w-]+))?",
    re.IGNORECASE,
)
TG_INVITE_RE = re.compile(r"invite=([\w-]+)", re.IGNORECASE)

RESERVED_SUFFIXES = (".example", ".test", ".invalid", ".localhost")
RESERVED_HOSTS = {"example.com", "example.org", "example.net"}
# Безобидные публичные ресурсы из учебных примеров (нужны для «безопасных» сообщений).
HARMLESS_HOSTS = {
    "docs.python.org",
    "github.com",
    "ru.wikipedia.org",
    "stepik.org",
    "t.me",
    "telegram.me",
}
PUBLIC_TELEGRAM_NAMES = {"durov", "telegram"}
# Условное обозначение кода в описаниях правил («t.me/+hash»), а не настоящий код.
PLACEHOLDER_CODES = {"hash"}


def _is_reserved_host(host: str) -> bool:
    return (
        host in RESERVED_HOSTS
        or host.endswith(RESERVED_SUFFIXES)
        or any(host.endswith("." + name) for name in RESERVED_HOSTS)
    )


def _defang(text: str) -> str:
    text = _DEFANG_BRACKETS_RE.sub(".", text)
    text = _DEFANG_HXXP_RE.sub("http", text)
    text = _DEFANG_TME_RE.sub(lambda m: f"{m.group(1).lower()}.me", text)
    return _DEFANG_PLUS_RE.sub(lambda m: f"{m.group(1).lower()}/+", text)


def _is_invalid_name(value: str) -> bool:
    return value.lower().startswith(INVALID_PREFIX) or INVALID_PREFIX in value.lower()


def find_leaks(text: str) -> list[str]:
    """Вернуть список найденных утечек (пусто, если текст безопасен)."""
    leaks: list[str] = []

    if BOT_TOKEN_RE.search(text):
        leaks.append("bot_token")
    if PHONE_RE.search(text):
        leaks.append("phone")
    if PASSPORT_RE.search(text):
        leaks.append("passport")
    if INN_RE.search(text):
        leaks.append("inn")
    for match in EMAIL_RE.finditer(text):
        domain = match.group(1).lower()
        if not _is_reserved_host(domain):
            leaks.append(f"email:{domain}")
    for match in MENTION_RE.finditer(text):
        if not _is_invalid_name(match.group(1)):
            leaks.append(f"mention:{match.group(1)}")

    plain = _defang(text)
    lowered = plain.lower()
    # Адреса электронной почты уже проверены: убираем, чтобы домен не считался сайтом.
    lowered = EMAIL_RE.sub(" ", lowered)
    for match in HOST_RE.finditer(lowered):
        host = match.group(1)
        if host not in HARMLESS_HOSTS and not _is_reserved_host(host):
            leaks.append(f"host:{host}")

    for match in TELEGRAM_RE.finditer(plain):
        plus, first, second = match.group(1), match.group(2), match.group(3)
        if plus:
            code = first
        elif first.lower() == "joinchat":
            code = second or ""
        else:
            if first.lower() not in PUBLIC_TELEGRAM_NAMES and not _is_invalid_name(first):
                leaks.append(f"telegram_name:{first}")
            continue
        if not code.lower().startswith(INVALID_PREFIX) and code.lower() not in PLACEHOLDER_CODES:
            leaks.append(f"telegram_invite:{code}")
    for match in TG_INVITE_RE.finditer(plain):
        if not match.group(1).lower().startswith(INVALID_PREFIX):
            leaks.append(f"telegram_invite:{match.group(1)}")

    return leaks
