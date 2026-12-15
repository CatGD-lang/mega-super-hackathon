"""Чистые правила статуса ручного действия (без aiogram и SQLite).

Веб-процесс не должен импортировать Telegram-зависимости ради одного маппинга
``running -> unknown``; поэтому правило живёт здесь и переиспользуется и API,
и потребителем очереди.
"""

from __future__ import annotations

import time

#: Захват старше этого возраста показывается как ``unknown`` (без записи в БД).
RUNNING_STALE_SECONDS = 10 * 60

ACTIONS = frozenset({"mute", "ban", "kick", "pin", "unpin", "delete", "unmute", "unban"})
STATUSES = ("queued", "running", "succeeded", "failed", "unknown")


def public_status(status: str, claimed_at: int | None, *, now: int | None = None) -> str:
    """Статус для API: зависший ``running`` показываем как ``unknown``.

    Это только отображение: строку в БД не трогаем и не переисполняем, чтобы
    не сломать живой захват другого процесса.
    """
    if status == "running" and claimed_at is not None:
        timestamp = int(time.time()) if now is None else int(now)
        if int(claimed_at) + RUNNING_STALE_SECONDS < timestamp:
            return "unknown"
    return status


__all__ = ["ACTIONS", "RUNNING_STALE_SECONDS", "STATUSES", "public_status"]
