"""Загрузка белого и чёрного списков ссылок.

Списки лежат в `data/links_deny.json` и `data/links_allow.json`.
Белый список имеет приоритет: если канал или домен есть в обоих файлах,
он считается разрешённым.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.analysis.links import Link, LinkKind

DATA_DIR = Path(__file__).with_name("data")
DENY_PATH = DATA_DIR / "links_deny.json"
ALLOW_PATH = DATA_DIR / "links_allow.json"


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
    return any(domain == entry or domain.endswith(f".{entry}") for entry in entries)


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
        if username:
            return username.lower() in self.allow_channels
        if title:
            lowered = title.lower()
            return any(channel in lowered for channel in self.allow_channels)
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
    """Загрузить оба списка один раз за жизнь процесса."""
    deny = _read(DENY_PATH)
    allow = _read(ALLOW_PATH)
    return LinkLists(
        deny_domains=frozenset(_normalize_domain(domain) for domain in _values(deny, "domains")),
        deny_channels=_values(deny, "channels"),
        deny_invites=_values(deny, "invites", lower=False),
        allow_domains=frozenset(_normalize_domain(domain) for domain in _values(allow, "domains")),
        allow_channels=_values(allow, "channels"),
        allow_invites=_values(allow, "invites", lower=False),
    )
