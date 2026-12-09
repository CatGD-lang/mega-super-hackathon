"""Сканер утечек для учебных примеров.

В упражнениях допускаются только заведомо недействительные данные:
домены из зарезервированных зон (RFC 2606/6761: .example, .test, .invalid,
example.com), ссылки-приглашения с кодом `EXAMPLE...`, имена Telegram длиннее
32 символов (Telegram таких не выдаёт), IP из документационных сетей
(RFC 5737), телефоны и номера документов только в замаскированном виде.
Реальные сайты и каналы, даже безобидные, считаются утечкой: ссылка из
тренажёра не должна вести на живой ресурс.

Сканер используется и генератором (отбрасывает небезопасные тексты),
и тестами (проверяют итоговый exercises.json). Маскировку ссылок
(«t . me», «[.]», «hxxp») раскрывает нормализатор ядра анализа.
"""

from __future__ import annotations

import re

from app.analysis.normalize import normalize_link_text

INVALID_PREFIX = "example"
TELEGRAM_NAME_MAX = 32  # длиннее Telegram не разрешает: такое имя заведомо не существует

BOT_TOKEN_RE = re.compile(r"(?<!\d)\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")
PHONE_RE = re.compile(r"(?<![\w+])(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")
PASSPORT_RE = re.compile(r"(?<!\d)\d{4}\s\d{6}(?!\d)")
INN_RE = re.compile(r"ИНН\s*\d{10,12}", re.IGNORECASE)
CARD_RE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
MENTION_RE = re.compile(r"(?<![\w.])@([A-Za-z]\w*)")
IP_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")

HOST_RE = re.compile(
    r"(?<![\w@.-])(?<![^/]/)((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,})(?![\w-])"
)
TELEGRAM_RE = re.compile(
    r"(?:t\.me|telegram\.me|telegram\.dog)/(\+?)([\w-]+)(?:/([\w-]+))?",
    re.IGNORECASE,
)
TG_INVITE_RE = re.compile(r"invite=([\w-]+)", re.IGNORECASE)
TG_RESOLVE_RE = re.compile(r"domain=([\w-]+)", re.IGNORECASE)

RESERVED_SUFFIXES = (".example", ".test", ".invalid", ".localhost")
RESERVED_HOSTS = {"example.com", "example.org", "example.net"}
# Сам домен Telegram допустим: путь (код или имя) проверяется отдельно.
TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
DOCUMENTATION_IP_PREFIXES = ("192.0.2.", "198.51.100.", "203.0.113.")
# Условное обозначение кода в описаниях правил («t.me/+hash»), а не настоящий код.
PLACEHOLDER_CODES = {"hash"}


def is_reserved_host(host: str) -> bool:
    host = host.lower()
    return (
        host in RESERVED_HOSTS
        or host.endswith(RESERVED_SUFFIXES)
        or any(host.endswith("." + name) for name in RESERVED_HOSTS)
    )


def is_invalid_name(value: str) -> bool:
    """Имя Telegram, которое не может принадлежать реальному каналу или человеку."""
    return len(value) > TELEGRAM_NAME_MAX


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
    if CARD_RE.search(text):
        leaks.append("card")
    for match in EMAIL_RE.finditer(text):
        domain = match.group(1).lower()
        if not is_reserved_host(domain):
            leaks.append(f"email:{domain}")
    for match in MENTION_RE.finditer(text):
        if not is_invalid_name(match.group(1)):
            leaks.append(f"mention:{match.group(1)}")

    # Ссылку проверяем такой, какой её увидит читатель (и ядро): без маскировки.
    plain = normalize_link_text(text, casefold=False)
    lowered = EMAIL_RE.sub(" ", plain.lower())  # домен почты уже проверен выше
    for match in HOST_RE.finditer(lowered):
        host = match.group(1)
        if host not in TELEGRAM_HOSTS and not is_reserved_host(host):
            leaks.append(f"host:{host}")
    for match in IP_RE.finditer(plain):
        if not match.group(1).startswith(DOCUMENTATION_IP_PREFIXES):
            leaks.append(f"ip:{match.group(1)}")

    for match in TELEGRAM_RE.finditer(plain):
        plus, first, second = match.group(1), match.group(2), match.group(3)
        if plus:
            code = first
        elif first.lower() == "joinchat":
            code = second or ""
        else:
            if not is_invalid_name(first):
                leaks.append(f"telegram_name:{first}")
            continue
        if not code.lower().startswith(INVALID_PREFIX) and code.lower() not in PLACEHOLDER_CODES:
            leaks.append(f"telegram_invite:{code}")
    for match in TG_INVITE_RE.finditer(plain):
        if not match.group(1).lower().startswith(INVALID_PREFIX):
            leaks.append(f"telegram_invite:{match.group(1)}")
    for match in TG_RESOLVE_RE.finditer(plain):
        if not is_invalid_name(match.group(1)):
            leaks.append(f"telegram_name:{match.group(1)}")

    return leaks
