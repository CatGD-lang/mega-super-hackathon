"""Разбор сроков из команд: ``30m``, ``2h``, ``1d``, ``1w``, ``2d 3h``, ``2д3ч``.

Единицы: минуты (``m``, ``м``, ``мин``), часы (``h``, ``ч``, ``час``), дни
(``d``, ``д``, ``дн``, ``день``), недели (``w``, ``н``, ``нед``). Составной срок
пишется через пробел или слитно, единицы не повторяются. Число без
единицы — ошибка: «30» может означать и минуты, и секунды.

Допустимый срок — от минуты до 366 дней (как в Bot API: ограничение
короче 30 секунд или длиннее 366 дней Telegram считает бессрочным).
"""

from __future__ import annotations

import re

MIN_DURATION = 60
MAX_DURATION = 366 * 86400
_TELEGRAM_MIN_TEMPORARY_DURATION = 30

_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
_UNIT_ALIASES = {
    "m": "m",
    "min": "m",
    "м": "m",
    "мин": "m",
    "минут": "m",
    "минуты": "m",
    "минута": "m",
    "h": "h",
    "ч": "h",
    "час": "h",
    "часа": "h",
    "часов": "h",
    "d": "d",
    "д": "d",
    "дн": "d",
    "день": "d",
    "дня": "d",
    "дней": "d",
    "w": "w",
    "н": "w",
    "нед": "w",
    "неделя": "w",
    "недели": "w",
    "недель": "w",
}
_TOKEN = re.compile(r"(\d+)\s*([a-zа-яё]+)")
_WHOLE = re.compile(rf"(?:\s*{_TOKEN.pattern})+\s*")


class DurationError(ValueError):
    """Срок не разобран."""


class DurationRangeError(DurationError):
    """Срок разобран, но короче минуты или длиннее 366 дней."""


def normalize_punishment_duration(seconds: int) -> int:
    """Короткий положительный срок округлить до минуты, а не до «навсегда»."""
    if 0 < seconds < _TELEGRAM_MIN_TEMPORARY_DURATION:
        return MIN_DURATION
    return seconds


def parse_duration(text: str) -> int:
    """Срок в секундах; ``DurationError``, если формат или границы неверны."""
    value = (text or "").strip().lower()
    if not value or _WHOLE.fullmatch(value) is None:
        raise DurationError(f"не похоже на срок: {text!r}")

    total = 0
    seen: set[str] = set()
    for amount, raw_unit in _TOKEN.findall(value):
        unit = _UNIT_ALIASES.get(raw_unit)
        if unit is None:
            raise DurationError(f"неизвестная единица срока: {raw_unit!r}")
        if unit in seen:
            raise DurationError(f"единица срока повторяется: {raw_unit!r}")
        seen.add(unit)
        if len(amount) > 9:  # заведомо больше 366 дней; не раздуваем int
            raise DurationRangeError("срок должен быть от 1 минуты до 366 дней")
        total += int(amount) * _UNIT_SECONDS[unit]
        if total > MAX_DURATION:
            break

    if not MIN_DURATION <= total <= MAX_DURATION:
        raise DurationRangeError("срок должен быть от 1 минуты до 366 дней")
    return total
