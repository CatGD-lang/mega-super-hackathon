"""Pydantic v2-модели ответов веб-API Phylax Chat Manager.

Модели только *описывают* текущие JSON-формы ``web/db_api.py`` и
``web/app.py``; они не меняют выдачу. У всех ``extra="allow"``: если бэкенд
добавит поля, валидация не упадёт (важно для постепенной миграции на PG).

``Page[T]`` — общий конверт постраничной выдачи: ``items`` + непрозрачный
``next_cursor`` + необязательный ``total`` (best effort).
"""

from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict

__all__ = [
    "ChatOut",
    "DashboardOut",
    "EventOut",
    "HealthOut",
    "Page",
    "ProblemDetail",
    "PunishmentOut",
    "QuarantineItem",
    "ReadyOut",
    "UserOut",
]

T = TypeVar("T")

_ALLOW = ConfigDict(extra="allow")


class Page(BaseModel, Generic[T]):
    """Постраничная выдача: ``next_cursor`` непрозрачен, ``None`` — конец."""

    items: list[T]
    next_cursor: str | None = None
    total: int | None = None

    model_config = _ALLOW


class HealthOut(BaseModel):
    """``GET /api/health``: живость + счётчики таблиц."""

    status: str
    generated_at: int
    tables: dict[str, int]

    model_config = _ALLOW


class ReadyOut(BaseModel):
    """``GET /api/ready``: готовность бэкенда (store/БД)."""

    status: str = "ok"
    backend: str | None = None
    database: str | None = None
    checks: dict[str, Any] | None = None

    model_config = _ALLOW


class ChatOut(BaseModel):
    """Элемент ``db_api.list_chats`` (чат + сводные счётчики)."""

    chat_id: int
    title: str | None = None
    enabled: bool = True
    mode: str = "review"
    review_threshold: int | None = None
    block_threshold: int | None = None
    max_warnings: int | None = None
    mute_duration: int | None = None
    ban_duration: int | None = None
    log_channel_id: int | None = None
    first_message_action: str | None = None
    edit_policy: str | None = None
    limit_action: str | None = None
    limit_duration: int | None = None
    org_id: int | None = None
    added_by: int | None = None
    created_at: int | None = None
    updated_at: int | None = None
    events_total: int | None = None
    blocks_total: int | None = None
    quarantine_open: int | None = None
    warnings_active: int | None = None
    punishments_active: int | None = None
    staff_count: int | None = None
    members_seen: int | None = None

    model_config = _ALLOW


class EventOut(BaseModel):
    """Элемент журнала ``db_api.list_events`` / карточка инцидента."""

    id: int
    chat_id: int
    message_id: int | None = None
    user_id: int | None = None
    full_name: str | None = None
    username: str | None = None
    verdict: str
    score: int = 0
    findings: list[dict[str, Any]] = []
    action: str = "none"
    rule_id: str | None = None
    created_at: int | None = None
    verdict_label: str | None = None
    categories: list[str] = []
    category: str | None = None
    text: str | None = None

    model_config = _ALLOW


class QuarantineItem(EventOut):
    """Элемент очереди карантина — та же форма, что и событие."""


class DashboardOut(BaseModel):
    """``GET /api/dashboard``: KPI, поток по дням, вердикты, категории."""

    generated_at: int
    days: int
    org_id: int | None = None
    kpis: dict[str, Any] = {}
    verdicts: dict[str, int] = {}
    daily: list[dict[str, Any]] = []
    categories: list[dict[str, Any]] = []
    chats: list[dict[str, Any]] = []

    model_config = _ALLOW


class UserOut(BaseModel):
    """Элемент ``db_api.list_users`` (участник + активные меры)."""

    chat_id: int
    user_id: int
    username: str | None = None
    full_name: str | None = None
    first_seen: int | None = None
    last_seen: int | None = None
    joined_at: int | None = None
    staff_role: str | None = None
    warnings_active: int | None = None
    punishments_active: int | None = None

    model_config = _ALLOW


class PunishmentOut(BaseModel):
    """Элемент ``db_api.list_punishments`` (реестр наказаний)."""

    id: int
    chat_id: int
    user_id: int
    kind: str
    until: int | None = None
    source: str | None = None
    moderator_id: int | None = None
    reason: str | None = None
    event_id: int | None = None
    created_at: int | None = None
    revoked_at: int | None = None

    model_config = _ALLOW


class ProblemDetail(BaseModel):
    """RFC 7807-ish описание ошибки (``type``/``title``/``status``/``detail``)."""

    type: str = "about:blank"
    title: str = ""
    status: int = 500
    detail: str | None = None

    model_config = _ALLOW
