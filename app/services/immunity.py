"""Временный иммунитет участника (команда ``/un``).

Иммунитет живёт в таблице ``immunities`` (миграция 006) и действует
``IMMUNITY_SECONDS``. Конвейер модерации проверяет его до анализа, а
просроченные записи игнорируются и чистятся при следующей выдаче.

Сервис не знает про Telegram: снятие ограничения в чате делает хендлер.
Журнал наказаний ``punishments`` используется, только если он есть.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable

from app.db.repositories import Repositories

IMMUNITY_SECONDS = 5 * 60


class ImmunityService:
    def __init__(
        self,
        repos: Repositories,
        *,
        clock: Callable[[], float] = time.time,
        duration: int = IMMUNITY_SECONDS,
    ) -> None:
        self.repos = repos
        self.clock = clock
        self.duration = duration

    async def grant(self, chat_id: int, user_id: int, *, granted_by: int | None = None) -> int:
        """Выдать иммунитет на ``duration`` секунд; вернуть момент окончания."""
        now = int(self.clock())
        until = now + self.duration
        await self.repos.immunities.grant(
            chat_id, user_id, until=until, granted_by=granted_by, now=now
        )
        return until

    async def is_active(self, chat_id: int, user_id: int) -> bool:
        return await self.repos.immunities.is_active(chat_id, user_id, now=int(self.clock()))

    async def mark_unmuted(self, chat_id: int, user_id: int) -> int:
        """Пометить снятыми действующие муты в журнале наказаний.

        Без таблицы ``punishments`` (старая БД) просто ничего не делает.
        """
        punishments = getattr(self.repos, "punishments", None)
        if punishments is None:
            return 0
        try:
            return await punishments.revoke_active(
                chat_id, user_id, ("mute",), now=int(self.clock())
            )
        except sqlite3.OperationalError:
            return 0
