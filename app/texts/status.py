"""Тексты команды ``status``: сведения об участнике чата."""

from __future__ import annotations

STATUS_CARD = """👤 <b>Статус участника:</b> {who}
ID: <code>{user_id}</code>

В чате с: {joined}
Активных предупреждений: {warns}
Действующие наказания: {punishments}"""

STATUS_UNKNOWN_DATE = "нет данных"
STATUS_NO_PUNISHMENTS = "нет"
STATUS_FOREVER = "бессрочно"
STATUS_PUNISHMENT = "{kind} ({until})"
STATUS_UNTIL = "до {date}"
STATUS_DATE_FORMAT = "%d.%m.%Y %H:%M UTC"

KIND_LABELS = {"mute": "мут", "ban": "бан"}
