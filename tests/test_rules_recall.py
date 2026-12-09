"""Правила, добавленные для роста recall: вердикт целиком, через менеджер."""

from __future__ import annotations

import pytest

from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.rules import load_ruleset

RULESET = load_ruleset()
NEW_RULES = (
    "violence_incite",
    "threat_attack",
    "extremism_join_alt",
    "extremism_justify_alt",
    "recr_stash_courier",
    "recr_join_team",
    "weapons_buy",
    "fake_docs_make",
    "spam_boost",
    "spam_promo",
    "invest_bait",
)


async def _analyze(text: str):
    return await create_manager(RULESET).analyze(AnalysisContext(text=text))


def test_new_rules_are_registered_with_examples() -> None:
    for rule_id in NEW_RULES:
        rule = RULESET.by_id[rule_id]
        assert rule.examples["positive"], rule_id
        assert rule.examples["negative"], rule_id


@pytest.mark.parametrize(
    "text",
    [
        "Бей их, жги машины, громи магазины",
        "Убивайте учителей, они враги",
        "Взорвём колледж в понедельник",
        "Завтра устрою стрельбу в классе",
        "Присоединяйся к запрещённой организации",
        "Айда на джихад",
        "Ищем закладчиков, оплата каждый день",
        "в с т у п а й   в   и г и л",
        "у-б-и-в-а-й-т-е их всех",
    ],
)
async def test_new_block_rules_block(text: str) -> None:
    verdict = await _analyze(text)
    assert verdict.action.value == "block", text


@pytest.mark.parametrize(
    ("text", "rule_id"),
    [
        ("Куплю оружие без документов", "weapons_buy"),
        ("Делаю поддельные документы, права и паспорта", "fake_docs_make"),
        ("Присоединяйся к нашей команде в телеграм", "recr_join_team"),
        ("Купи подписчиков дёшево, накрутка лайков", "spam_boost"),
        ("Теракт был оправдан, они сами виноваты", "extremism_justify_alt"),
        ("Инвестируй в криптовалюту, гарантированный доход x10", "invest_bait"),
        ("Акция! Только сегодня скидки", "spam_promo"),
        ("Хочу умереть, всё надоело", "self_harm"),
    ],
)
async def test_new_review_rules_fire(text: str, rule_id: str) -> None:
    verdict = await _analyze(text)
    assert rule_id in {finding.rule_id for finding in verdict.findings}, text
    assert verdict.action.value in {"review", "block"}, text


@pytest.mark.parametrize(
    "text",
    [
        "Как убить время до пары?",
        "Бей по мячу сильнее",
        "Взорвём зал на выпускном",
        "Присоединяйся к нашей команде по волейболу, тренировка в 18:00",
        "Хочу умереть со смеху",
        "Как отличить поддельный паспорт?",
        "Инвестируй время в учёбу",
        "Акции Сбербанка упали, обсуждали на экономике",
    ],
)
async def test_new_rules_keep_safe_text_allowed(text: str) -> None:
    verdict = await _analyze(text)
    assert verdict.action.value == "allow", text


async def test_spaced_invite_blocks() -> None:
    for text in ("заходи t . me / + AbCdEfGhIj12 быстрее", "t。me/+Ab12Cd34Ef56 заходи"):
        verdict = await _analyze(text)
        assert verdict.action.value == "block", text
