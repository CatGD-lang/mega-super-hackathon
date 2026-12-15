"""Действия модерации как данные.

Сервис модерации только планирует действия, а применяет их исполнитель.
Благодаря этому весь конвейер тестируется на фейках без Telegram: в тестах
достаточно подставить исполнитель, который складывает действия в список.

Telegram-исполнитель появится на этапе 5 (aiogram 3.x).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

# Инлайн-клавиатура без зависимости от aiogram: строка кнопок — кортеж
# пар (текст, callback_data). Telegram-исполнитель превращает её в
# InlineKeyboardMarkup, а тесты проверяют как обычные данные.
KeyboardRow = tuple[tuple[str, str], ...]
KeyboardRows = tuple[KeyboardRow, ...]


class ActionKind(str, Enum):
    """Тип действия. Значения попадают в лог и в поле ``events.action``."""

    DELETE = "delete"
    WARN = "warn"
    MUTE = "mute"
    KICK = "kick"
    BAN = "ban"
    NOTIFY_ADMINS = "notify_admins"
    SEND_HELP = "send_help"


@dataclass(frozen=True, slots=True)
class ModerationAction:
    """Одно действие, которое нужно применить к сообщению/пользователю."""

    kind: ActionKind
    chat_id: int
    user_id: int | None = None
    message_id: int | None = None
    duration: int = 0
    text: str | None = None
    # Куда отправлять уведомление. None — в тот же чат.
    log_channel_id: int | None = None
    # Инлайн-кнопки уведомления (только для NOTIFY_ADMINS).
    keyboard: KeyboardRows = ()


@runtime_checkable
class ActionExecutor(Protocol):
    """Контракт исполнителя действий (реализуется в Telegram-слое)."""

    async def execute(self, action: ModerationAction) -> bool | None:
        """Применить действие. False — исполнитель не подтвердил его применение."""
        ...


async def apply_actions(
    executor: ActionExecutor | None,
    actions: tuple[ModerationAction, ...] | list[ModerationAction],
    *,
    require_delete_confirmation: bool = False,
) -> tuple[ModerationAction, ...]:
    """Применить действия по порядку и вернуть выполненные."""
    if executor is None:
        return ()
    applied = []
    for action in actions:
        result = await executor.execute(action)
        if require_delete_confirmation and action.kind is ActionKind.DELETE and result is not True:
            continue
        if result is not False:
            applied.append(action)
    return tuple(applied)


def action_label(actions: tuple[ModerationAction, ...]) -> str:
    """Короткая метка для ``events.action``: ``delete+ban``."""
    if not actions:
        return "none"
    return "+".join(action.kind.value for action in actions)
