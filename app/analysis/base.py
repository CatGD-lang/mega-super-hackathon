"""Базовые типы ядра анализа.

Типы не знают про Telegram и БД: их использует и слой правил, и будущая
модель темы №2. Детектор возвращает только `Finding`, а решение
(`Verdict`) собирается из них одной функцией `aggregate`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, ClassVar, Protocol, runtime_checkable

if TYPE_CHECKING:
    from app.analysis.links import LinkExtraction

MAX_SCORE = 100
CROSS_CATEGORY_BONUS = 10
CROSS_CATEGORY_BONUS_CAP = 20
FORCE_BLOCK = "block"


class Category(str, Enum):
    """Категории нарушения. Совпадают с ключами `rules.json`."""

    RECRUITMENT = "RECRUITMENT"
    EXTREMISM = "EXTREMISM"
    VIOLENCE = "VIOLENCE"
    ILLEGAL_GOODS = "ILLEGAL_GOODS"
    SCAM = "SCAM"
    SELF_HARM = "SELF_HARM"
    PRIVACY = "PRIVACY"
    SPAM = "SPAM"
    SUSPICIOUS = "SUSPICIOUS"


class Severity(str, Enum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @classmethod
    def from_score(cls, score: int) -> Severity:
        """Перевести score в severity по диапазонам из спецификации."""
        for severity, (low, high) in SEVERITY_RANGES.items():
            if low <= score <= high:
                return severity
        raise ValueError(f"score вне 0..{MAX_SCORE}: {score}")


SEVERITY_RANGES: dict[Severity, tuple[int, int]] = {
    Severity.INFO: (0, 9),
    Severity.LOW: (10, 29),
    Severity.MEDIUM: (30, 49),
    Severity.HIGH: (50, 69),
    Severity.CRITICAL: (70, 100),
}


class ActionHint(str, Enum):
    """Рекомендация правила. Наказание всё равно выбирает матрица чата."""

    CONTRIBUTE = "contribute"
    REVIEW = "review"
    BLOCK = "block"
    REVIEW_NO_PUNISH = "review_no_punish"


class VerdictAction(str, Enum):
    ALLOW = "allow"
    REVIEW = "review"
    BLOCK = "block"


@dataclass(frozen=True, slots=True)
class AnalysisInput:
    """Всё, что детекторы знают о сообщении.

    `normalized` заполняется один раз в начале конвейера. Если он пуст,
    keywords-детектор нормализует текст сам.
    """

    text: str
    normalized: str = ""
    urls: tuple[str, ...] = ()
    forwarded: dict | None = None
    links: LinkExtraction | None = None
    entities: tuple[dict, ...] = ()
    forward_from: str | None = None
    author_name: str | None = None
    author_username: str | None = None

    @property
    def effective_text(self) -> str:
        return self.normalized or self.text


@dataclass(frozen=True, slots=True)
class Finding:
    """Сработавшее правило. Один детектор может вернуть несколько."""

    rule_id: str
    title: str
    category: Category
    severity: Severity
    score: int
    action_hint: ActionHint
    detector: str
    explain: str = ""
    force_action: str | None = None
    sensitive: bool = False
    evidence: str | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.score <= MAX_SCORE:
            raise ValueError(f"{self.rule_id}: score вне 0..{MAX_SCORE}")
        if self.force_action not in {None, FORCE_BLOCK}:
            raise ValueError(f"{self.rule_id}: неизвестный force_action {self.force_action!r}")


@dataclass(frozen=True, slots=True)
class Verdict:
    """Итог агрегации: score, действие и объяснение для админа."""

    score: int
    action: VerdictAction
    findings: tuple[Finding, ...] = ()
    categories: tuple[Category, ...] = ()
    no_punish: bool = False
    forced: bool = False
    # Анализ не смог отработать (таймаут/сбой): решение неизвестно.
    # Такое сообщение нельзя ни пропускать молча, ни наказывать.
    degraded: bool = False

    @property
    def triggered(self) -> bool:
        return bool(self.findings)

    @property
    def top_finding(self) -> Finding | None:
        if not self.findings:
            return None
        return max(self.findings, key=lambda finding: (finding.score, finding.rule_id))

    @property
    def punishable(self) -> bool:
        return bool(self.findings) and not self.no_punish


def aggregate(
    findings: Sequence[Finding],
    *,
    review_threshold: int = 30,
    block_threshold: int = 70,
    max_score: int = MAX_SCORE,
) -> Verdict:
    """Собрать вердикт: максимум, бонус за категории, пороги чата.

    Сумма score намеренно не используется: десять слабых сигналов не
    должны давать блок. `force_action: block` и `review_no_punish`
    переопределяют пороги.
    """
    if not 0 <= review_threshold <= block_threshold <= max_score:
        raise ValueError(
            "нужно 0 <= review_threshold <= block_threshold <= max_score, "
            f"получено {review_threshold}/{block_threshold}/{max_score}"
        )

    items = tuple(findings)
    if not items:
        # Нет находок — наказывать нечего. Без этой ветки порог review=0
        # (`/threshold 0 70`) отправлял на проверку и удалял вообще все
        # сообщения чата, а block=0 блокировал даже чистый текст.
        return Verdict(score=0, action=VerdictAction.ALLOW, findings=(), categories=())

    categories = tuple(sorted({finding.category for finding in items}, key=lambda c: c.value))
    base = max((finding.score for finding in items), default=0)
    bonus = min(
        CROSS_CATEGORY_BONUS * max(0, len(categories) - 1),
        CROSS_CATEGORY_BONUS_CAP,
    )
    score = min(max_score, base + bonus)

    forced = any(finding.force_action == FORCE_BLOCK for finding in items)
    # Самоповреждение переопределяет всё: если оно есть, наказывать нельзя,
    # даже когда рядом сработало ещё и спам-правило. Иначе «Думаю о суициде»
    # рядом с рекламой удалялось и наказывалось, а помощь не отправлялась.
    no_punish = any(
        finding.sensitive or finding.action_hint is ActionHint.REVIEW_NO_PUNISH for finding in items
    )

    if forced:
        action = VerdictAction.BLOCK
    elif no_punish:
        action = VerdictAction.REVIEW
    elif score >= block_threshold:
        action = VerdictAction.BLOCK
    elif score >= review_threshold:
        action = VerdictAction.REVIEW
    else:
        action = VerdictAction.ALLOW

    return Verdict(
        score=score,
        action=action,
        findings=items,
        categories=categories,
        no_punish=no_punish,
        forced=forced,
    )


@runtime_checkable
class Detector(Protocol):
    """Контракт детектора. Модель темы №2 реализует его же."""

    name: ClassVar[str]

    def detect(self, content: AnalysisInput) -> Sequence[Finding]:
        """Вернуть сработавшие правила; пустая последовательность — чисто."""
        ...
