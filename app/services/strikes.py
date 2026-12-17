"""Матрица наказаний и страйки.

Правило (`Finding`) лишь рекомендует действие, а конкретное наказание
выбирает чат. Матрица:

- до лимита предупреждений — ``warn``;
- на лимите — ``mute`` на ``mute_duration`` секунд;
- сверх лимита — ``ban`` на ``ban_duration`` секунд (0 = навсегда).

Это поведение по умолчанию (``limit_action=None``); счётчик при нём не
обнуляется, поэтому нарушение после мута ведёт к бану. Админ может
выбрать действие на лимите (``/warnaction mute|kick|ban [срок]``):

- ``mute`` и ``kick`` обнуляют счётчик (``reset_warnings``): наказанный
  начинает с нуля;
- ``ban`` счётчик оставляет: вернувшийся после бана сразу получает
  наказание снова.

``decide`` (автоконвейер) и ``escalate`` (ручной ``/warn``) используют
одну и ту же политику, поэтому результат не зависит от источника варна.

``force_action: block`` (чёрный список) не ждёт страйков: бан сразу.
``review_no_punish`` (самоповреждение) не наказывается никогда.

Модуль не знает про Telegram: решение — это данные, а применяет их
исполнитель действий.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.analysis.base import Verdict, VerdictAction
from app.utils.duration import normalize_punishment_duration

DEFAULT_WARN_TTL = 7 * 24 * 3600  # неделя
DEFAULT_MAX_WARNINGS = 3


class Punishment(str, Enum):
    NONE = "none"
    WARN = "warn"
    KICK = "kick"
    MUTE = "mute"
    BAN = "ban"


# Действия, которые админ может назначить на лимит варнов.
LIMIT_ACTIONS = frozenset({Punishment.MUTE, Punishment.KICK, Punishment.BAN})
# После них счётчик обнуляется (после бана — нет).
RESETTING = frozenset({Punishment.MUTE, Punishment.KICK})


def _parse_limit_action(value: object) -> Punishment | None:
    """Значение из БД (``'mute'``/``'kick'``/``'ban'``/``None``) -> наказание."""
    if value is None or value == "":
        return None
    try:
        action = Punishment(str(value))
    except ValueError:
        return None
    return action if action in LIMIT_ACTIONS else None


@dataclass(frozen=True, slots=True)
class StrikeDecision:
    """Что сделать с нарушителем и как изменится счётчик страйков.

    ``warnings_after`` — счётчик с учётом нового нарушения; если
    ``reset_warnings``, исполнитель после наказания обнуляет его
    (``WarningRepository.revoke_all_active``).
    """

    punishment: Punishment = Punishment.NONE
    warnings_before: int = 0
    warnings_after: int = 0
    duration: int = 0
    reason: str = ""
    reset_warnings: bool = False


@dataclass(frozen=True, slots=True)
class StrikePolicy:
    """Матрица наказаний конкретного чата."""

    max_warnings: int = DEFAULT_MAX_WARNINGS
    mute_duration: int = 3600
    ban_duration: int = 0
    warn_ttl: int = DEFAULT_WARN_TTL
    # None — поведение по умолчанию (мут на лимите, бан сверх лимита).
    limit_action: Punishment | None = None
    # Срок мута/бана на лимите; 0 — брать mute_duration/ban_duration чата.
    limit_duration: int = 0

    def __post_init__(self) -> None:
        if self.max_warnings <= 0:
            raise ValueError("max_warnings должен быть положительным")
        if self.mute_duration < 0 or self.ban_duration < 0 or self.limit_duration < 0:
            raise ValueError("длительности не могут быть отрицательными")
        if self.limit_action not in LIMIT_ACTIONS and self.limit_action is not None:
            raise ValueError("limit_action: только mute, kick или ban")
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
            limit_action=_parse_limit_action(getattr(chat, "limit_action", None)),
            limit_duration=int(getattr(chat, "limit_duration", 0) or 0),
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
                duration=normalize_punishment_duration(self.ban_duration),
                reason="force_action",
            )

        if verdict.action is VerdictAction.REVIEW:
            # Спорное сообщение удаляется/уходит на проверку, но страйка нет.
            return StrikeDecision(
                warnings_before=active_warnings,
                warnings_after=active_warnings,
            )

        return self.escalate(active_warnings)

    def escalate(self, active_warnings: int) -> StrikeDecision:
        """Наказание за новое предупреждение при ``active_warnings`` действующих.

        Общая точка для автоконвейера и ручного ``/warn``: страйк уже
        признан, осталось выбрать меру по матрице чата.
        """
        if active_warnings < 0:
            raise ValueError("active_warnings не может быть отрицательным")

        after = active_warnings + 1
        if after < self.max_warnings:
            return StrikeDecision(
                punishment=Punishment.WARN,
                warnings_before=active_warnings,
                warnings_after=after,
                reason="warn",
            )

        if self.limit_action is None:
            # По умолчанию: мут ровно на лимите, дальше бан; счётчик не сбрасывается.
            if after == self.max_warnings:
                return self._limit_decision(Punishment.MUTE, active_warnings, after)
            return self._limit_decision(Punishment.BAN, active_warnings, after)
        return self._limit_decision(self.limit_action, active_warnings, after)

    def _limit_decision(
        self,
        punishment: Punishment,
        active_warnings: int,
        after: int,
    ) -> StrikeDecision:
        if punishment is Punishment.MUTE:
            duration = self.limit_duration or self.mute_duration
        elif punishment is Punishment.BAN:
            duration = self.limit_duration or self.ban_duration
        else:
            duration = 0
        # Сброс только при явно выбранном действии: мут/кик «закрывают» счёт.
        reset = self.limit_action is not None and punishment in RESETTING
        return StrikeDecision(
            punishment=punishment,
            warnings_before=active_warnings,
            warnings_after=after,
            duration=normalize_punishment_duration(duration),
            reason=punishment.value,
            reset_warnings=reset,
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
    return " ".join(parts) or "меньше 1 мин"
