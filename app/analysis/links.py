"""Извлечение и классификация ссылок.

Работает по уже раскрытому тексту (`normalize_link_text`), поэтому
«t . me / +AbC», «t[.]me» и «hxxp» попадают в те же правила, что и
обычные ссылки. Детектор ссылок использует только этот модуль.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from app.analysis.normalize import has_obfuscation, normalize_link_text

SHORTENER_DOMAINS = frozenset(
    {
        "bit.ly",
        "buff.ly",
        "clck.ru",
        "clc.am",
        "cutt.ly",
        "dlvr.it",
        "goo.gl",
        "is.gd",
        "ow.ly",
        "qps.ru",
        "rebrand.ly",
        "s.id",
        "shorturl.at",
        "t.co",
        "tinyurl.com",
        "u.to",
        "vk.cc",
        "ya.cc",
    }
)

TELEGRAM_DOMAINS = ("t.me", "telegram.me", "telegram.dog")
RESERVED_TELEGRAM_PATHS = frozenset(
    {
        "addlist",
        "addstickers",
        "addtheme",
        "boost",
        "c",
        "contact",
        "invoice",
        "iv",
        "joinchat",
        "login",
        "proxy",
        "s",
        "setlanguage",
        "share",
        "socks",
    }
)
TRAILING_PUNCTUATION = ".,;:!?)]}>\"'"

URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"'\[\]{}]+", re.IGNORECASE)
# Голый домен без схемы: «pornhub.com», «spankbang.com/video».
# Не матчит email и часть уже найденного URL: перед доменом не должно
# быть буквы, цифры, «@», точки, слэша или дефиса. Длины метки и число
# меток ограничены (RFC 1035: метка <= 63, имя <= 253), иначе перебор
# стартовых позиций на длинном тексте даёт квадратичное время.
BARE_DOMAIN_RE = re.compile(
    r"(?<![\w@./-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){1,10}[a-z]{2,24}"
    r"(?:/[^\s<>\"'\[\]{}]{0,2048})?",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
TG_INVITE_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
TG_JOIN_RE = re.compile(r"tg://join\?invite=([A-Za-z0-9_-]+)", re.IGNORECASE)
TG_RESOLVE_RE = re.compile(r"tg://resolve\?domain=([A-Za-z0-9_]+)", re.IGNORECASE)
TG_PRIVATE_MESSAGE_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/c/(\d+)(?:/(\d+))?",
    re.IGNORECASE,
)
TG_PUBLIC_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z0-9_]{3,})(?:/(\d+))?",
    re.IGNORECASE,
)
IP_HOST_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


class LinkKind(str, Enum):
    INVITE = "invite"
    MENTION = "mention"
    MESSAGE_LINK = "message_link"
    URL = "url"
    EMAIL = "email"
    IP = "ip"


@dataclass(frozen=True, slots=True)
class Link:
    kind: LinkKind
    normalized: str
    domain: str | None = None
    username: str | None = None
    message_id: int | None = None
    invite_hash: str | None = None
    is_shortener: bool = False


@dataclass(frozen=True, slots=True)
class LinkExtraction:
    links: tuple[Link, ...]
    obfuscated: bool

    @property
    def kinds(self) -> frozenset[LinkKind]:
        return frozenset(link.kind for link in self.links)


def _trim(value: str) -> str:
    return value.rstrip(TRAILING_PUNCTUATION)


def _domain_of(url: str) -> str | None:
    host = url.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0]
    host = host.rsplit("@", 1)[-1].split(":", 1)[0].lower().removeprefix("www.")
    return host or None


def _telegram_links(text: str) -> list[Link]:
    found: list[Link] = []

    for match in TG_INVITE_RE.finditer(text):
        found.append(
            Link(
                kind=LinkKind.INVITE,
                normalized=_trim(match.group(0)),
                invite_hash=match.group(1),
            )
        )
    for match in TG_JOIN_RE.finditer(text):
        found.append(
            Link(
                kind=LinkKind.INVITE,
                normalized=_trim(match.group(0)),
                invite_hash=match.group(1),
            )
        )
    for match in TG_PRIVATE_MESSAGE_RE.finditer(text):
        found.append(
            Link(
                kind=LinkKind.MESSAGE_LINK,
                normalized=_trim(match.group(0)).lower(),
                message_id=int(match.group(2)) if match.group(2) else None,
            )
        )
    for match in TG_RESOLVE_RE.finditer(text):
        username = match.group(1).lower()
        found.append(
            Link(
                kind=LinkKind.MENTION,
                normalized=_trim(match.group(0)).lower(),
                username=username,
            )
        )

    for match in TG_PUBLIC_RE.finditer(text):
        username = match.group(1).lower()
        if username in RESERVED_TELEGRAM_PATHS:
            continue
        message_id = int(match.group(2)) if match.group(2) else None
        found.append(
            Link(
                kind=LinkKind.MESSAGE_LINK if message_id is not None else LinkKind.MENTION,
                normalized=_trim(match.group(0)).lower(),
                username=username,
                message_id=message_id,
            )
        )
    return found


def _other_links(text: str) -> list[Link]:
    found: list[Link] = []

    for match in EMAIL_RE.finditer(text):
        found.append(Link(kind=LinkKind.EMAIL, normalized=_trim(match.group(0)).lower()))

    for match in URL_RE.finditer(text):
        url = _trim(match.group(0))
        domain = _domain_of(url)
        if domain is None or domain in TELEGRAM_DOMAINS:
            continue
        is_ip = bool(IP_HOST_RE.match(domain))
        found.append(
            Link(
                kind=LinkKind.IP if is_ip else LinkKind.URL,
                normalized=url.lower(),
                domain=domain,
                is_shortener=domain in SHORTENER_DOMAINS,
            )
        )

    for match in BARE_DOMAIN_RE.finditer(text):
        url = _trim(match.group(0))
        domain = _domain_of(url)
        if domain is None or domain in TELEGRAM_DOMAINS:
            # Telegram-ссылки уже разобраны отдельно: иначе один и тот же
            # инвайт попадал в находки дважды (invite и url).
            continue
        found.append(
            Link(
                kind=LinkKind.URL,
                normalized=url.lower(),
                domain=domain,
                is_shortener=domain in SHORTENER_DOMAINS,
            )
        )
    return found


def extract_links(text: str, urls: tuple[str, ...] = ()) -> LinkExtraction:
    """Собрать ссылки из текста и URL-сущностей сообщения.

    URL-сущности добавляются отдельно: у сообщения может быть видимый
    текст-обманка, а настоящий адрес лежит в entity.
    """
    normalized = normalize_link_text(text, casefold=False)
    if urls:
        normalized = (
            f"{normalized} {' '.join(normalize_link_text(url, casefold=False) for url in urls)}"
        )

    candidates = [*_telegram_links(normalized), *_other_links(normalized)]

    def identity(link: Link) -> tuple[object, ...]:
        """Одинаковая ссылка в разных записях не должна дублироваться."""
        if link.kind is LinkKind.INVITE:
            return (link.kind, link.invite_hash)
        if link.kind is LinkKind.MENTION:
            return (link.kind, link.username)
        if link.kind is LinkKind.MESSAGE_LINK:
            return (link.kind, link.username, link.message_id)
        return (link.kind, link.normalized)

    unique: list[Link] = []
    seen: set[tuple[object, ...]] = set()
    for link in candidates:
        key = identity(link)
        if key in seen:
            continue
        seen.add(key)
        unique.append(link)

    return LinkExtraction(
        links=tuple(unique),
        obfuscated=has_obfuscation(text) or any(has_obfuscation(url) for url in urls),
    )
