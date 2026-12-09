"""Настройки варнов чата: разбор ``/warnaction`` и описание действия на лимите.

Чистая логика без Telegram и БД; хендлеры ``/warnlimit`` и ``/warnaction``
лежат в ``app.handlers.pins``, а ``/settings`` берёт описание отсюда же.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.strikes import LIMIT_ACTIONS, Punishment, format_duration
from app.texts import ru
from app.utils.duration import DurationError, parse_duration

MIN_WARN_LIMIT = 1
MAX_WARN_LIMIT = 20
RESET_WORDS = frozenset({"default", "reset", "сброс", "умолчание"})


class WarnActionError(ValueError):
    """Неверные аргументы ``/warnaction``; ``text`` — готовый ответ пользователю."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


@dataclass(frozen=True, slots=True)
class WarnAction:
    """Разобранный ``/warnaction``: ``action=None`` — вернуть поведение по умолчанию."""

    action: Punishment | None
    duration: int = 0


def parse_warn_limit(raw: str) -> int | None:
    """Число 1..20 или None, если аргумент не подходит."""
    value = raw.strip()
    if not value.isascii() or not value.isdigit():
        return None
    number = int(value)
    return number if MIN_WARN_LIMIT <= number <= MAX_WARN_LIMIT else None


def parse_warn_action(raw: str) -> WarnAction:
    """``mute 2h`` / ``kick`` / ``ban 7d`` / ``default`` -> ``WarnAction``."""
    parts = raw.strip().split(maxsplit=1)
    if not parts:
        raise WarnActionError(ru.WARNACTION_USAGE)
    word = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""

    if word in RESET_WORDS:
        if rest:
            raise WarnActionError(ru.WARNACTION_USAGE)
        return WarnAction(None)

    try:
        action = Punishment(word)
    except ValueError:
        raise WarnActionError(ru.WARNACTION_USAGE) from None
    if action not in LIMIT_ACTIONS:
        raise WarnActionError(ru.WARNACTION_USAGE)

    if not rest:
        return WarnAction(action)
    if action is Punishment.KICK:
        raise WarnActionError(ru.WARNACTION_KICK_NO_DURATION)
    try:
        return WarnAction(action, parse_duration(rest))
    except DurationError:
        raise WarnActionError(ru.WARNACTION_BAD_DURATION) from None


def describe_limit_action(
    action: str | None,
    limit_duration: int,
    *,
    mute_duration: int,
    ban_duration: int,
) -> str:
    """Человекочитаемое действие на лимите варнов (для ``/settings`` и ``/warnaction``)."""
    if action == Punishment.MUTE.value:
        return ru.LIMIT_ACTION_MUTE.format(
            duration=format_duration(limit_duration or mute_duration)
        )
    if action == Punishment.KICK.value:
        return ru.LIMIT_ACTION_KICK
    if action == Punishment.BAN.value:
        return ru.LIMIT_ACTION_BAN.format(duration=format_duration(limit_duration or ban_duration))
    return ru.LIMIT_ACTION_DEFAULT


def describe_chat_limit(chat: object) -> str:
    """То же по строке ``chats`` (любой объект с полями)."""
    return describe_limit_action(
        getattr(chat, "limit_action", None),
        int(getattr(chat, "limit_duration", 0) or 0),
        mute_duration=int(getattr(chat, "mute_duration", 3600)),
        ban_duration=int(getattr(chat, "ban_duration", 0)),
    )
