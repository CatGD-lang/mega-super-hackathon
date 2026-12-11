"""Тесты менеджера анализа: параллельный запуск, агрегация, таймауты."""

from __future__ import annotations

import threading

import pytest

from app.analysis.base import AnalysisInput, Finding, VerdictAction
from app.analysis.detectors.classifier import ClassifierSettings
from app.analysis.links import Link, LinkExtraction, LinkKind
from app.analysis.manager import AnalysisContext, AnalysisManager, create_manager
from app.analysis.rules import load_ruleset

RULESET = load_ruleset()


@pytest.fixture
def manager() -> AnalysisManager:
    return create_manager(RULESET, only_detectors=["keywords", "links"])


@pytest.mark.asyncio
async def test_manager_basic_flow(manager: AnalysisManager) -> None:
    context = AnalysisContext(text="Переходи в наш телеграм-канал t.me/+AbCdEf")
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert verdict.action in {VerdictAction.REVIEW, VerdictAction.BLOCK}
    assert verdict.score > 0


@pytest.mark.asyncio
async def test_manager_clean_message(manager: AnalysisManager) -> None:
    context = AnalysisContext(text="Привет, как дела?")
    verdict = await manager.analyze(context)
    assert not verdict.triggered
    assert verdict.action == VerdictAction.ALLOW
    assert verdict.score == 0


@pytest.mark.asyncio
async def test_manager_invite_link_triggers(manager: AnalysisManager) -> None:
    context = AnalysisContext(text="Вступайте t.me/+AbCdEfGhIj")
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert any(f.rule_id == "recr_invite_link" for f in verdict.findings)


@pytest.mark.asyncio
async def test_manager_multiple_categories_bonus(manager: AnalysisManager) -> None:
    # Сообщение, попадающее в RECRUITMENT и SPAM
    text = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"
    context = AnalysisContext(text=text)
    verdict = await manager.analyze(context)
    assert len(verdict.categories) >= 2
    # Бонус за категории должен добавиться
    base_max = max(f.score for f in verdict.findings)
    assert verdict.score >= base_max


@pytest.mark.asyncio
async def test_manager_self_harm_no_punish(manager: AnalysisManager) -> None:
    context = AnalysisContext(text="Думаю о суициде, жизнь не имеет смысла")
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert verdict.no_punish is True
    assert verdict.action == VerdictAction.REVIEW


@pytest.mark.asyncio
async def test_manager_deny_list_force_block(manager: AnalysisManager) -> None:
    context = AnalysisContext(text="t.me/recruit_example")
    verdict = await manager.analyze(context)
    assert verdict.forced is True
    assert verdict.action == VerdictAction.BLOCK


@pytest.mark.asyncio
async def test_manager_uses_precomputed_normalization(manager: AnalysisManager) -> None:
    context = AnalysisContext(
        text="не важно",
        normalized="вступай в игил",  # extremism_join должен сработать
    )
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert any(f.rule_id == "extremism_join" for f in verdict.findings)


class HungDetector:
    """Детектор, который не вернётся, пока тест не выставит событие.

    Событие выставляется только после ответа менеджера, поэтому таймаут
    срабатывает без гонок на sleep. Если таймаут сломан, через RELEASE_LIMIT
    секунд детектор вернёт блокирующую находку и вердикт станет BLOCK.
    """

    name = "hung"
    RELEASE_LIMIT = 10.0

    def __init__(self) -> None:
        self.release = threading.Event()

    def detect(self, content: AnalysisInput) -> list[Finding]:
        self.release.wait(timeout=self.RELEASE_LIMIT)
        return [RULESET.by_id["recr_invite_link"].to_finding(self.name, "hung")]


@pytest.mark.asyncio
async def test_manager_total_timeout_returns_review() -> None:
    """Общий таймаут — fail-closed: решение уходит на ручную проверку.

    Раньше здесь возвращался ALLOW, поэтому при медленном детекторе даже
    сообщение с force_action: block проходило как чистое.
    """
    # Общий таймаут намного меньше таймаута детектора: срабатывает именно он.
    hung = HungDetector()
    slow_manager = create_manager(
        RULESET, detector_timeout=60.0, total_timeout=0.05, classifier=ClassifierSettings()
    )
    slow_manager.detectors = [hung]  # type: ignore[list-item]
    try:
        verdict = await slow_manager.analyze(AnalysisContext(text="Переходи в наш телеграм-канал"))
    finally:
        hung.release.set()
    # Находок нет, но вердикт не ALLOW: админ проверит сообщение сам.
    assert verdict.action == VerdictAction.REVIEW
    assert verdict.degraded is True
    assert not verdict.findings


@pytest.mark.asyncio
async def test_manager_detector_timeout_isolated() -> None:
    # Зависший детектор отрезается своим таймаутом, остальные отрабатывают.
    hung = HungDetector()
    manager = create_manager(
        RULESET,
        detector_timeout=0.3,
        total_timeout=60.0,
        only_detectors=["keywords"],
        classifier=ClassifierSettings(),
    )
    manager.detectors = [*manager.detectors, hung]  # type: ignore[list-item]
    try:
        verdict = await manager.analyze(AnalysisContext(text="Переходи в наш телеграм-канал"))
    finally:
        hung.release.set()
    assert "recr_join_call" in {finding.rule_id for finding in verdict.findings}
    assert all(finding.detector != "hung" for finding in verdict.findings)
    assert verdict.action == VerdictAction.REVIEW


def test_create_manager_factory() -> None:
    mgr = create_manager(RULESET, only_detectors=["keywords"])
    assert isinstance(mgr, AnalysisManager)
    assert len(mgr.detectors) == 1
    assert mgr.detectors[0].name == "keywords"


@pytest.mark.asyncio
async def test_manager_links_from_entities(manager: AnalysisManager) -> None:
    # URL приходит в entities, а не в тексте
    context = AnalysisContext(text="нажми сюда", urls=("https://t.me/+AbCdEf",))
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert any(f.rule_id == "recr_invite_link" for f in verdict.findings)


@pytest.mark.asyncio
async def test_manager_forwarded_deny() -> None:
    manager = create_manager(RULESET, only_detectors=["forwarded"])
    context = AnalysisContext(
        text="...",
        forwarded={"forward_from_chat": {"id": -100123, "username": "recruit_example"}},
    )
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert any(f.rule_id == "forward_deny" for f in verdict.findings)


@pytest.mark.asyncio
async def test_manager_mentions_deny() -> None:
    manager = create_manager(RULESET, only_detectors=["mentions"])

    links = LinkExtraction(
        links=(
            Link(
                kind=LinkKind.MENTION,
                normalized="t.me/recruit_example",
                username="recruit_example",
            ),
        ),
        obfuscated=False,
    )
    context = AnalysisContext(text="@recruit_example", links=links)
    verdict = await manager.analyze(context)
    assert verdict.triggered
    assert any(f.rule_id == "mention_deny" for f in verdict.findings)
