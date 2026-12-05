"""Матрица наказаний и страйки.

Правило (`Finding`) лишь рекомендует действие, а конкретное наказание
выбирает чат. Матрица:

- до лимита предупреждений — ``warn``;
- на лимите — ``mute`` на ``mute_duration`` секунд;
- сверх лимита — ``ban`` на ``ban_duration`` секунд (0 = навсегда).

``force_action: block`` (чёрный список) не ждёт страйков: бан сразу.
``review_no_punish`` (самоповреждение) не наказывается никогда.

Модуль не знает про Telegram: решение — это данные, а применяет их
исполнитель действий.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.analysis.base import Verdict, VerdictAction

DEFAULT_WARN_TTL = 7 * 24 * 3600  # неделя
DEFAULT_MAX_WARNINGS = 3


class Punishment(str, Enum):
    NONE = "none"
    WARN = "warn"
    KICK = "kick"
    MUTE = "mute"
    BAN = "ban"


@dataclass(frozen=True, slots=True)
class StrikeDecision:
    """Что сделать с нарушителем и как изменится счётчик страйков."""

    punishment: Punishment = Punishment.NONE
    warnings_before: int = 0
    warnings_after: int = 0
    duration: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class StrikePolicy:
    """Матрица наказаний конкретного чата."""

    max_warnings: int = DEFAULT_MAX_WARNINGS
    mute_duration: int = 3600
    ban_duration: int = 0
    warn_ttl: int = DEFAULT_WARN_TTL

    def __post_init__(self) -> None:
        if self.max_warnings <= 0:
            raise ValueError("max_warnings должен быть положительным")
        if self.mute_duration < 0 or self.ban_duration < 0:
            raise ValueError("длительности не могут быть отрицательными")
        if self.warn_ttl <= 0:
            raise ValueError("warn_ttl должен быть положительным")

    @classmethod
    def from_chat(cls, chat: object, *, warn_ttl: int = DEFAULT_WARN_TTL) -> StrikePolicy:
        """Собрать политику из строки ``chats`` (любой объект с полями)."""
        return cls(
            max_warnings=int(getattr(chat, "max_warnings", DEFAULT_MAX_WARNINGS)),
            mute_duration=int(getattr(chat, "mute_duration", 3600)),
            ban_duration=int(getattr(chat, "ban_duration", 0)),
            warn_ttl=warn_ttl,
        )

    def decide(self, verdict: Verdict, active_warnings: int) -> StrikeDecision:
        """Выбрать наказание по вердикту и числу активных страйков."""
        if active_warnings < 0:
            raise ValueError("active_warnings не может быть отрицательным")

        if verdict.action is VerdictAction.ALLOW or not verdict.punishable:
            return StrikeDecision(
                warnings_before=active_warnings,
                warnings_after=active_warnings,
            )

        if verdict.forced:
            after = active_warnings + 1
            return StrikeDecision(
                punishment=Punishment.BAN,
                warnings_before=active_warnings,
                warnings_after=after,
                duration=self.ban_duration,
                reason="force_action",
            )

        if verdict.action is VerdictAction.REVIEW:
            # Спорное сообщение удаляется/уходит на проверку, но страйка нет.
            return StrikeDecision(
                warnings_before=active_warnings,
                warnings_after=active_warnings,
            )

        after = active_warnings + 1
        if after < self.max_warnings:
            return StrikeDecision(
                punishment=Punishment.WARN,
                warnings_before=active_warnings,
                warnings_after=after,
                reason="warn",
            )
        if after == self.max_warnings:
            return StrikeDecision(
                punishment=Punishment.MUTE,
                warnings_before=active_warnings,
                warnings_after=after,
                duration=self.mute_duration,
                reason="mute",
            )
        return StrikeDecision(
            punishment=Punishment.BAN,
            warnings_before=active_warnings,
            warnings_after=after,
            duration=self.ban_duration,
            reason="ban",
        )


def render_template(template: str, **values: object) -> str:
    """Подставить ``%name%`` в шаблон, не трогая остальной текст."""
    result = template
    for name, value in values.items():
        result = result.replace(f"%{name}%", str(value))
    return result


def format_duration(seconds: int) -> str:
    """Человекочитаемый срок: ``0`` — навсегда, иначе дни/часы/минуты."""
    if seconds <= 0:
        return "навсегда"

    days, remainder = divmod(int(seconds), 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60

    parts: list[str] = []
    if days:
        parts.append(f"{days} д")
    if hours:
        parts.append(f"{hours} ч")
    if minutes:
        parts.append(f"{minutes} мин")
    return " ".join(parts) or "меньше минуты"
