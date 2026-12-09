"""Справка об участнике для ``/me``: вход в чат, варны и действующие наказания.

Цель команды ищет ``app.services.manual.resolve_target``, здесь только данные.
Читаются они через репозитории; если таблиц миграции 003 нет (старая БД),
соответствующие строки получаются пустыми, а не падением.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

from app.db.repositories import Repositories

# Действующими считаются только мут и бан: warn и kick разовые.
ACTIVE_KINDS = ("mute", "ban")


@dataclass(frozen=True, slots=True)
class PunishmentInfo:
    """Действующее наказание: вид и срок (``until=None`` — бессрочно)."""

    kind: str
    until: int | None


@dataclass(frozen=True, slots=True)
class MemberStatus:
    """``joined_at=None`` и ``punishments=None`` — данных нет (бот не видел вход, нет таблицы)."""

    joined_at: int | None
    warnings: int
    warn_limit: int
    punishments: tuple[PunishmentInfo, ...] | None


async def member_status(
    repos: Repositories,
    chat_id: int,
    user_id: int,
    *,
    warn_limit: int,
    clock: Callable[[], float] = time.time,
) -> MemberStatus:
    now = int(clock())
    joined_at: int | None = None
    try:
        seen = await repos.seen_users.get(chat_id, user_id)
    except sqlite3.OperationalError:
        seen = None
    if seen is not None:
        joined_at = seen.joined_at

    punishments: tuple[PunishmentInfo, ...] | None
    try:
        records = await repos.punishments.list_active(chat_id, user_id, kinds=ACTIVE_KINDS, now=now)
    except sqlite3.OperationalError:
        punishments = None
    else:
        punishments = tuple(PunishmentInfo(record.kind, record.until) for record in records)

    warnings = await repos.warnings.count_active(chat_id, user_id, now=now)
    return MemberStatus(joined_at, warnings, warn_limit, punishments)
