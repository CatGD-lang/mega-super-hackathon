"""Загрузка белого и чёрного списков ссылок.

Списки лежат в `app/analysis/data/links_deny.json` и
`app/analysis/data/links_allow.json`. Дополнительно чёрный список
пополняется локальными host-файлами из `filters/` (если папка есть):
это генерируемые списки взрослых, игровых и фейковых доменов, в git
они не входят. Белый список имеет приоритет: если канал или домен есть
в обоих файлах, он считается разрешённым.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.analysis.links import Link, LinkKind

DATA_DIR = Path(__file__).with_name("data")
DENY_PATH = DATA_DIR / "links_deny.json"
ALLOW_PATH = DATA_DIR / "links_allow.json"

# Локальные host-файлы: `filters/extensions/{porn,gambling}/*/hosts`
# в формате hosts и `filters/blocked-sites.txt` со списком URL.
ROOT_DIR = Path(__file__).resolve().parents[2]
FILTERS_DIR = ROOT_DIR / "filters"
HOSTS_CATEGORIES = ("porn", "gambling", "fakenews")

_HOSTS_LINE = re.compile(
    r"^(?:0\.0\.0\.0|127\.0\.0\.1|::1|255\.255\.255\.255)\s+(\S+)",
    re.IGNORECASE,
)
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")
_LOCAL_NAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "localhost6",
        "local",
        "broadcasthost",
        "ip6-localhost",
        "ip6-loopback",
    }
)


def _read(path: Path) -> Mapping[str, Any]:
    """Прочитать JSON-список; битый или отсутствующий файл — пустой список."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _values(data: Mapping[str, Any], key: str, *, lower: bool = True) -> frozenset[str]:
    raw = data.get(key, [])
    if not isinstance(raw, list):
        return frozenset()

    values: set[str] = set()
    for item in raw:
        value = str(item).strip()
        if not value:
            continue
        values.add(value.lower() if lower else value)
    return frozenset(values)


def _normalize_domain(value: str) -> str:
    return value.lower().removeprefix("www.").strip(".")


def _domain_matches(domain: str, entries: frozenset[str]) -> bool:
    """Совпадение по домену или любому родительскому суффиксу.

    Для больших списков (десятки тысяч доменов) перебираем суффиксы
    `a.b.c -> b.c -> c`, а не весь набор через `endswith`.
    """
    if not entries:
        return False

    suffix = domain
    while True:
        if suffix in entries:
            return True
        _, separator, rest = suffix.partition(".")
        if not separator:
            return False
        suffix = rest


def _clean_domain(value: str) -> str | None:
    """Привести запись host-файла к домену или отбросить её."""
    domain = _normalize_domain(value.strip())
    if domain in _LOCAL_NAMES or not _DOMAIN_RE.match(domain):
        return None
    return domain


def _read_hosts(path: Path) -> frozenset[str]:
    """Прочитать hosts-файл: `0.0.0.0 domain` / `127.0.0.1 domain`."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset()

    domains: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _HOSTS_LINE.match(line)
        if match is None:
            continue
        domain = _clean_domain(match.group(1))
        if domain is not None:
            domains.add(domain)
    return frozenset(domains)


def _read_blocked_sites(path: Path) -> frozenset[str]:
    """Прочитать `blocked-sites.txt`: URL или голый домен в каждой строке."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset()

    domains: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        candidate = line if "://" in line else f"http://{line}"
        try:
            host = urlsplit(candidate).hostname
        except ValueError:
            continue
        if host is None:
            continue
        domain = _clean_domain(host)
        if domain is not None:
            domains.add(domain)
    return frozenset(domains)


def load_hosts_domains(filters_dir: Path | None = None) -> frozenset[str]:
    """Собрать запрещённые домены из локальной папки `filters/`.

    Папка необязательна: в чистом клоне её нет, и бот работает только
    с `links_deny.json`. Ошибки чтения не должны ломать старт.
    """
    base = FILTERS_DIR if filters_dir is None else filters_dir
    domains: set[str] = set()

    extensions = base / "extensions"
    for category in HOSTS_CATEGORIES:
        # rglob: у fakenews файл лежит прямо в category/hosts, у porn
        # и gambling — в подпапках источников.
        for hosts in sorted((extensions / category).rglob("hosts")):
            domains.update(_read_hosts(hosts))

    domains.update(_read_blocked_sites(base / "blocked-sites.txt"))
    return frozenset(domains)


@dataclass(frozen=True, slots=True)
class LinkLists:
    """Домены, каналы и инвайты из links_deny.json и links_allow.json."""

    deny_domains: frozenset[str] = frozenset()
    deny_channels: frozenset[str] = frozenset()
    deny_invites: frozenset[str] = frozenset()
    allow_domains: frozenset[str] = frozenset()
    allow_channels: frozenset[str] = frozenset()
    allow_invites: frozenset[str] = frozenset()

    def is_allowed_link(self, link: Link) -> bool:
        """Ссылка целиком в белом списке: её можно не считать подозрительной."""
        if link.kind is LinkKind.INVITE:
            return bool(link.invite_hash) and link.invite_hash in self.allow_invites

        if link.username:
            return link.username.lower() in self.allow_channels

        if link.domain:
            return _domain_matches(_normalize_domain(link.domain), self.allow_domains)

        return False

    def is_denied_link(self, link: Link) -> bool:
        """Проверить ссылку, канал или инвайт; белый список важнее чёрного."""
        if link.kind is LinkKind.INVITE:
            invite = link.invite_hash
            if not invite or invite in self.allow_invites:
                return False
            return invite in self.deny_invites

        if link.username:
            username = link.username.lower()
            if username in self.allow_channels:
                return False
            return username in self.deny_channels

        if link.domain:
            domain = _normalize_domain(link.domain)
            if _domain_matches(domain, self.allow_domains):
                return False
            return _domain_matches(domain, self.deny_domains)

        return False

    def is_allowed_channel(self, username: str | None = None, title: str | None = None) -> bool:
        """Канал в белом списке.

        Название сверяется целиком, а не подстрокой: иначе канал
        «telegram recruit_example» попадал в белый список из-за слова
        «telegram» и обнулял правило `forward_deny` из чёрного списка.
        """
        if username:
            return username.lower() in self.allow_channels
        if title:
            return title.strip().lower() in self.allow_channels
        return False

    def is_denied_channel(self, username: str | None = None, title: str | None = None) -> bool:
        """Проверить источник пересылки по username или названию канала."""
        if username:
            lowered = username.lower()
            if lowered in self.allow_channels:
                return False
            if lowered in self.deny_channels:
                return True

        if title:
            lowered = title.lower()
            if self.is_allowed_channel(None, title):
                return False
            if any(channel in lowered for channel in self.deny_channels):
                return True

        return False


def forward_source(forwarded: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """Вернуть `(username, title)` источника пересылки."""
    if not forwarded:
        return None, None

    chat = forwarded.get("forward_from_chat")
    user = forwarded.get("forward_from")
    chat = chat if isinstance(chat, Mapping) else {}
    user = user if isinstance(user, Mapping) else {}

    username = chat.get("username") or user.get("username")
    title = chat.get("title") or forwarded.get("forward_sender_name")
    return (
        str(username) if username else None,
        str(title) if title else None,
    )


@lru_cache(maxsize=1)
def load_link_lists() -> LinkLists:
    """Загрузить оба списка один раз за жизнь процесса.

    К доменам из `links_deny.json` добавляются локальные host-файлы
    из `filters/`, если они есть.
    """
    deny = _read(DENY_PATH)
    allow = _read(ALLOW_PATH)
    deny_domains = frozenset(_normalize_domain(domain) for domain in _values(deny, "domains"))
    return LinkLists(
        deny_domains=deny_domains | load_hosts_domains(),
        deny_channels=_values(deny, "channels"),
        deny_invites=_values(deny, "invites", lower=False),
        allow_domains=frozenset(_normalize_domain(domain) for domain in _values(allow, "domains")),
        allow_channels=_values(allow, "channels"),
        allow_invites=_values(allow, "invites", lower=False),
    )
