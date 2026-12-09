"""Сборка детекторов из `rules.json`.

Реестр падает на старте, если для включённого правила нет реализации.
Так новая запись в JSON не может молча выключиться.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING

from app.analysis.detectors.classifier import ClassifierDetector, ClassifierSettings
from app.analysis.detectors.forwarded import ForwardedDetector
from app.analysis.detectors.keywords import KeywordsDetector
from app.analysis.detectors.links_detector import LinksDetector
from app.analysis.detectors.mentions import MentionsDetector
from app.analysis.detectors.profile import ProfileDetector
from app.analysis.rules import Rule, Ruleset

if TYPE_CHECKING:
    from app.analysis.base import Detector


class RegistryError(ValueError):
    """Правило ссылается на детектор, которого нет в сборке."""


CLASSIFIER_NAME = ClassifierDetector.name

BUILDERS = {
    "forwarded": ForwardedDetector,
    "keywords": KeywordsDetector,
    "links": LinksDetector,
    "mentions": MentionsDetector,
    # Опциональный: profile-правила в rules.json выключены (enabled/mvp=false).
    "profile": ProfileDetector,
}


def _group(rules: Iterable[Rule]) -> dict[str, tuple[Rule, ...]]:
    grouped: dict[str, list[Rule]] = {}
    for rule in rules:
        grouped.setdefault(rule.detector, []).append(rule)
    return {name: tuple(items) for name, items in grouped.items()}


def build_detectors(
    ruleset: Ruleset,
    *,
    only: Collection[str] | None = None,
    mvp_only: bool = True,
    enabled_only: bool = True,
    classifier: ClassifierSettings | None = None,
) -> tuple[Detector, ...]:
    """Собрать детекторы для выбранных правил.

    `only` ограничивает сборку (удобно на этапе, пока не все детекторы
    готовы). Без `only` требуются реализации всех включённых правил.

    Классификатор (тема №2) не привязан к правилам: он добавляется, только
    если задан URL (`classifier` или переменная `CLASSIFIER_URL`) и он не
    исключён через `only`.
    """
    if only is not None:
        unknown = set(only) - set(BUILDERS) - {CLASSIFIER_NAME}
        if unknown:
            raise RegistryError(f"неизвестные детекторы: {sorted(unknown)}")

    selected = ruleset.select(mvp_only=mvp_only, enabled_only=enabled_only)
    if only is not None:
        selected = tuple(rule for rule in selected if rule.detector in only)

    grouped = _group(selected)
    missing = set(grouped) - set(BUILDERS)
    if missing:
        raise RegistryError(f"нет реализации детекторов: {sorted(missing)}")

    detectors: list[Detector] = [BUILDERS[name](rules) for name, rules in grouped.items()]

    settings = classifier if classifier is not None else ClassifierSettings.from_env()
    if settings.enabled and (only is None or CLASSIFIER_NAME in only):
        detectors.append(
            ClassifierDetector(
                settings.url,
                timeout=settings.timeout,
                failure_threshold=settings.failure_threshold,
                cooldown=settings.cooldown,
                w_regex=settings.w_regex,
                w_model=settings.w_model,
            )
        )
    return tuple(detectors)
