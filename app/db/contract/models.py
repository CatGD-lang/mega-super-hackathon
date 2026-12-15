"""Contract DTOs shared by every store backend (SQLite demo and PostgreSQL).

Single source of truth: ``app/db/repositories.py`` re-exports these classes, so
handlers, tests and the web layer keep importing from the old place while the
PostgreSQL implementation can build the very same objects.

Row convention
--------------
Every backend must return rows whose keys are the **SQLite column names**, so a
single ``from_row`` works for both drivers:

* ``findings_json`` instead of JSONB ``findings``  -> ``findings::text AS findings_json``
* ``options_json``  instead of JSONB ``options_json`` -> keep the name, cast to text
* booleans: SQLite 0/1 ints, PostgreSQL ``True``/``False`` (both are truthy-checked
  through ``bool()``)

Values are never leaked as driver objects: only ints, floats, strings, None,
bools, list/dict from JSON.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any


def now_ts(now: int | None = None) -> int:
    """Unix epoch seconds; honours an injected ``now`` (tests freeze time)."""
    return int(time.time()) if now is None else int(now)


@dataclass(frozen=True, slots=True)
class Chat:
    chat_id: int
    title: str | None
    enabled: bool
    mode: str
    review_threshold: int
    block_threshold: int
    max_warnings: int
    mute_duration: int
    ban_duration: int
    log_channel_id: int | None
    first_message_action: str
    edit_policy: str
    created_at: int
    updated_at: int
    # Миграция 004: действие на лимите варнов (None — по умолчанию: мут, затем бан).
    limit_action: str | None = None
    limit_duration: int = 0
    # Миграция 009: привязка чата к организации портала.
    org_id: int | None = None
    added_by: int | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Chat:
        data = dict(row)
        data["enabled"] = bool(data["enabled"])
        # Колонки, добавленные чужими миграциями, этой строке не мешают.
        known = {field.name for field in fields(cls)}
        return cls(**{name: value for name, value in data.items() if name in known})


@dataclass(frozen=True, slots=True)
class ChatFilter:
    chat_id: int
    detector: str
    enabled: bool
    weight: float
    threshold: int | None
    options: dict[str, Any]

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ChatFilter:
        data = dict(row)
        data["enabled"] = bool(data["enabled"])
        raw = data.pop("options_json")
        data["options"] = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        return cls(**data)


@dataclass(frozen=True, slots=True)
class WhitelistEntry:
    chat_id: int
    user_id: int
    added_by: int | None
    reason: str
    created_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> WhitelistEntry:
        return cls(**dict(row))


@dataclass(frozen=True, slots=True)
class Warning:
    id: int
    chat_id: int
    user_id: int
    moderator_id: int | None
    rule_id: str | None
    reason: str
    created_at: int
    expires_at: int | None
    revoked_at: int | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Warning:
        data = dict(row)
        data.pop("org_id", None)
        return cls(**data)


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    chat_id: int
    message_id: int | None
    user_id: int | None
    verdict: str
    score: int
    findings: list[dict[str, Any]]
    action: str
    rule_id: str | None
    created_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Event:
        data = dict(row)
        data.pop("org_id", None)
        data.pop("auto_delete_confirmed_at", None)  # SQLite quarantine read-model metadata.
        raw = data.pop("findings_json")
        data["findings"] = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        return cls(**data)


@dataclass(frozen=True, slots=True)
class PendingDelete:
    chat_id: int
    message_id: int
    delete_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> PendingDelete:
        data = dict(row)
        known = {field.name for field in fields(cls)}
        return cls(**{name: value for name, value in data.items() if name in known})


@dataclass(frozen=True, slots=True)
class SeenUser:
    chat_id: int
    user_id: int
    username: str | None
    full_name: str
    first_seen: int
    last_seen: int
    joined_at: int | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SeenUser:
        return cls(**dict(row))


@dataclass(frozen=True, slots=True)
class ChatRole:
    """Последний известный статус участника в чате Telegram.

    ``status`` — значение ``ChatMemberStatus`` (``creator``, ``administrator``…),
    ``is_admin`` — True только для владельца/администратора. Это кеш ответа
    Telegram, а не роль сотрудника (``staff``) и не роль организации.
    """

    chat_id: int
    user_id: int
    status: str
    is_admin: bool
    checked_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ChatRole:
        data = dict(row)
        data["is_admin"] = bool(data["is_admin"])
        return cls(**data)


@dataclass(frozen=True, slots=True)
class PunishmentRecord:
    id: int
    chat_id: int
    user_id: int
    kind: str
    until: int | None
    source: str
    moderator_id: int | None
    reason: str
    event_id: int | None
    created_at: int
    revoked_at: int | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> PunishmentRecord:
        data = dict(row)
        data.pop("org_id", None)
        return cls(**data)


@dataclass(frozen=True, slots=True)
class StaffMember:
    chat_id: int
    user_id: int
    role: str
    added_by: int | None
    created_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> StaffMember:
        return cls(**dict(row))


@dataclass(frozen=True, slots=True)
class Immunity:
    chat_id: int
    user_id: int
    until: int
    granted_by: int | None
    created_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Immunity:
        return cls(**dict(row))


@dataclass(frozen=True, slots=True)
class Lockdown:
    chat_id: int
    kind: str
    until: int | None
    permissions: dict[str, Any] | None
    kicked: int
    created_by: int | None
    created_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Lockdown:
        data = dict(row)
        raw = data.pop("permissions_json", None)
        data["permissions"] = json.loads(raw) if isinstance(raw, str) else raw
        return cls(**data)


@dataclass(frozen=True, slots=True)
class ChatRule:
    chat_id: int
    text: str
    updated_by: int | None
    updated_at: int

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ChatRule:
        return cls(**dict(row))


# ------------------------------------------------------------- paging -------


@dataclass(frozen=True, slots=True)
class Page:
    """Keyset page: ``next_cursor`` is opaque, ``None`` means "no more rows".

    Cursors are opaque strings so a backend can change their encoding (epoch,
    ``"id:created_at"``, base64 JSON) without breaking clients.
    """

    items: list[Any]
    next_cursor: str | None = None

    def __len__(self) -> int:
        return len(self.items)

    @property
    def has_more(self) -> bool:
        return self.next_cursor is not None


__all__ = [
    "Chat",
    "ChatFilter",
    "ChatRule",
    "Event",
    "Immunity",
    "Lockdown",
    "Page",
    "PendingDelete",
    "PunishmentRecord",
    "SeenUser",
    "StaffMember",
    "Warning",
    "WhitelistEntry",
    "now_ts",
]
