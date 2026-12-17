"""Тексты команды ``status``: сведения об участнике чата."""

from __future__ import annotations

STATUS_CARD = """👤 <b>Об участнике:</b> {who}
Telegram ID: <code>{user_id}</code>

Дата вступления или первого появления: {joined}
❕ Действующие предупреждения: {warns}
🔒 Действующие ограничения: {punishments}"""

STATUS_UNKNOWN_DATE = "нет данных"
STATUS_NO_PUNISHMENTS = "нет"
STATUS_FOREVER = "бессрочно"
STATUS_PUNISHMENT = "{kind} ({until})"
STATUS_UNTIL = "до {date}"
STATUS_DATE_FORMAT = "%d.%m.%Y %H:%M UTC"

KIND_LABELS = {"mute": "запрет писать", "ban": "блокировка"}
