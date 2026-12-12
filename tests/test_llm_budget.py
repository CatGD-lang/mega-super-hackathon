"""Денежный бюджет LLM: `AI_BUDGET_USD` + `AI_PRICE_PER_MTOK`.

Лимит «в долларах» имеет смысл только вместе с ценой за миллион токенов:
сумма без цены не переводится в деньги, поэтому такой бюджет не включается,
а `make_router` предупреждает об этом при старте (молчаливое «бюджет есть,
но не считается» — худший из вариантов).
"""

from __future__ import annotations

import logging

import httpx
import pytest

from app.analysis.llm.budget import Budget
from app.analysis.llm.cache import MemoryVerdictCache
from app.analysis.llm.client import OpenAIChatClient
from app.analysis.llm.config import LLMConfig
from app.analysis.llm.router import LLMRouter, make_router

NOW = 1_700_000_000.0
DAY = 86_400.0


def test_money_not_enforced_without_price() -> None:
    budget = Budget(10, 400, budget_usd=5.0, price_per_mtok=0.0)
    assert budget.money_enforced is False
    assert budget.cost_for(1_000_000) == 0.0
    assert budget.snapshot(NOW)["money_enforced"] is False
    assert budget.snapshot(NOW)["budget_usd"] == 5.0


async def test_money_limit_blocks_calls_once_exhausted() -> None:
    # 2 USD за миллион токенов; 1 млн токенов «стоит» 2 USD.
    budget = Budget(1000, 400, budget_usd=2.0, price_per_mtok=2.0)
    assert budget.money_enforced is True
    assert await budget.admit(NOW) is True
    await budget.charge(1_000_000, NOW)

    snapshot = budget.snapshot(NOW)
    assert snapshot["spent_usd"] == pytest.approx(2.0)
    assert snapshot["money_enforced"] is True

    assert await budget.admit(NOW) is False  # денег больше нет
    # Сброс на новые сутки возвращает бюджет.
    assert await budget.admit(NOW + DAY) is True


async def test_money_limit_keeps_call_limit_working() -> None:
    budget = Budget(1, 400, budget_usd=100.0, price_per_mtok=0.01)
    assert await budget.admit(NOW) is True
    assert await budget.admit(NOW) is False  # упёрлись в лимит вызовов
    assert budget.snapshot(NOW)["spent_usd"] == 0.0


async def test_charge_accumulates_cost_and_ignores_garbage() -> None:
    budget = Budget(10, 400, budget_usd=10.0, price_per_mtok=1.0)
    await budget.charge(250_000, NOW)
    await budget.charge(-1000, NOW)  # отрицательное не уменьшает расход
    snapshot = budget.snapshot(NOW)
    assert snapshot["tokens"] == 250_000
    assert snapshot["spent_usd"] == pytest.approx(0.25)


def test_config_parses_budget_env() -> None:
    config = LLMConfig.from_env(
        {
            "AI_ENABLED": "1",
            "AI_BASE_URL": "https://aggregator.example/v1",
            "AI_MODEL_CHEAP": "cheap",
            "AI_BUDGET_USD": "12.5",
            "AI_PRICE_PER_MTOK": "0.6",
        }
    )
    assert config.budget_usd == pytest.approx(12.5)
    assert config.price_per_mtok == pytest.approx(0.6)

    defaults = LLMConfig.from_env({})
    assert defaults.budget_usd == 0.0
    assert defaults.price_per_mtok == 0.0

    garbage = LLMConfig.from_env({"AI_BUDGET_USD": "много", "AI_PRICE_PER_MTOK": "nan"})
    assert garbage.budget_usd == 0.0
    assert garbage.price_per_mtok == 0.0


def test_make_router_warns_when_price_missing(caplog: pytest.LogCaptureFixture) -> None:
    config = LLMConfig(
        enabled=True,
        base_url="https://aggregator.example/v1",
        api_key="secret",
        model_cheap="cheap",
        budget_usd=3.0,
    )
    with caplog.at_level(logging.WARNING, logger="app.analysis.llm.router"):
        router = make_router(config)

    assert isinstance(router, LLMRouter)
    assert router.budget.budget_usd == 3.0
    assert router.budget.price_per_mtok == 0.0
    assert router.budget.money_enforced is False
    assert any("AI_PRICE_PER_MTOK" in record.getMessage() for record in caplog.records)


def test_make_router_wires_budget_from_config() -> None:
    config = LLMConfig(
        enabled=True,
        base_url="https://aggregator.example/v1",
        api_key="secret",
        model_cheap="cheap",
        budget_usd=4.0,
        price_per_mtok=0.5,
    )
    router = make_router(config)
    assert router.budget.budget_usd == 4.0
    assert router.budget.price_per_mtok == 0.5
    assert router.budget.money_enforced is True


async def test_router_degrades_when_money_runs_out() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "model": "cheap",
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"verdict":"allow","score":5,"confidence":0.9,'
                                '"categories":[],"rule_ids":[]}'
                            )
                        }
                    }
                ],
                "usage": {"total_tokens": 1000},
            },
        )

    config = LLMConfig(
        enabled=True,
        base_url="https://aggregator.example/v1",
        api_key="secret",
        model_cheap="cheap",
        budget_usd=0.001,
        price_per_mtok=1000.0,  # 1000 USD за миллион токенов
    )
    client = OpenAIChatClient(config.base_url, "secret", transport=httpx.MockTransport(handler))
    budget = Budget(
        config.max_calls_per_day,
        config.max_tokens_per_call,
        budget_usd=config.budget_usd,
        price_per_mtok=config.price_per_mtok,
    )
    router = LLMRouter(config, client, MemoryVerdictCache(), budget)

    first = await router.analyze("привет", chat_id=1)
    assert first.degraded is False
    assert len(calls) == 1

    # Первый вызов уже израсходовал весь денежный лимит — дальше сеть не нужна.
    second = await router.analyze("другой текст", chat_id=1)
    assert second.degraded is True
    assert second.reason == "budget"
    assert len(calls) == 1
