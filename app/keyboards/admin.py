"""Инлайн-клавиатура ручной проверки.

Клавиатура описывается простыми данными — строками пар
``(текст, callback_data)``. aiogram-типы здесь не используются: сервис
модерации и тесты остаются независимыми от Telegram, а исполнитель
превращает кортежи в ``InlineKeyboardMarkup``.

Формат callback_data: ``review:<action>:<event_id>``, например
``review:ban:42``. По ``event_id`` админ применяет решение к конкретному
сообщению из очереди ``ReviewQueue``.
"""

from __future__ import annotations

from app.services.actions import KeyboardRows
from app.texts import ru

CALLBACK_PREFIX = "review"

# Действия, которые умеет применять сервис модерации.
KEEP = "keep"
DELETE = "delete"
WARN = "warn"
MUTE = "mute"
KICK = "kick"
BAN = "ban"
WHITELIST = "whitelist"

REVIEW_ACTIONS = frozenset({KEEP, DELETE, WARN, MUTE, KICK, BAN, WHITELIST})


def review_keyboard(event_id: int) -> KeyboardRows:
    """Кнопки под уведомлением о сообщении, ушедшем на проверку."""

    def button(action: str, label: str) -> tuple[str, str]:
        return label, f"{CALLBACK_PREFIX}:{action}:{event_id}"

    return (
        (button(KEEP, ru.BTN_KEEP), button(DELETE, ru.BTN_DELETE)),
        (button(WARN, ru.BTN_WARN), button(MUTE, ru.BTN_MUTE)),
        (button(KICK, ru.BTN_KICK), button(BAN, ru.BTN_BAN)),
        (button(WHITELIST, ru.BTN_WHITELIST),),
    )


def parse_review_callback(data: str) -> tuple[str, int] | None:
    """Разобрать ``review:<action>:<event_id>``; None — callback чужой."""
    if not data:
        return None

    parts = data.split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX:
        return None

    action, raw_event_id = parts[1], parts[2]
    if action not in REVIEW_ACTIONS or not raw_event_id.isdecimal():
        return None
    if len(raw_event_id) > 19 or (event_id := int(raw_event_id)) > 2**63 - 1:
        return None
    return action, event_id
