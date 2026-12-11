"""Тесты LLM-роутера: деградация, кеш, эскалация, бюджет, парсинг, конфиг.

Сеть имитируется `httpx.MockTransport`: реальных запросов нет.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from app.analysis.base import VerdictAction
from app.analysis.llm.budget import Budget
from app.analysis.llm.cache import MemoryVerdictCache, cache_key
from app.analysis.llm.client import OpenAIChatClient
from app.analysis.llm.config import LLMConfig
from app.analysis.llm.prompt import SYSTEM_PROMPT, build_messages
from app.analysis.llm.router import LLMRouter, LLMVerdict

BASE_URL = "http://agg.local/v1"
_BASE_CONFIG: dict[str, object] = {
    "enabled": True,
    "base_url": BASE_URL,
    "api_key": "secret",
    "model_cheap": "cheap",
    "model_strong": "strong",
    "timeout_s": 1.0,
    "escalate_below": 0.55,
}


def _chat(content: str, status: int = 200) -> httpx.Response:
    """Ответ OpenAI-совместимого API с заданным `content`."""
    return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})


def _verdict_json(
    verdict: str = "allow",
    score: int = 10,
    confidence: float = 0.9,
    reasons: list[str] | None = None,
    rules: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "verdict": verdict,
            "score": score,
            "confidence": confidence,
            "reasons": reasons or [],
            "rules": rules or [],
        },
        ensure_ascii=False,
    )


def _router(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    cache: MemoryVerdictCache | None = None,
    budget: Budget | None = None,
    **overrides: object,
) -> LLMRouter:
    config = LLMConfig(**{**_BASE_CONFIG, **overrides})  # type: ignore[arg-type]
    client = OpenAIChatClient(BASE_URL, "secret", transport=httpx.MockTransport(handler))
    resolved_budget = budget or Budget(config.max_calls_per_day, config.max_tokens_per_call)
    return LLMRouter(config, client, cache or MemoryVerdictCache(), resolved_budget)


def _payload(request: httpx.Request) -> dict:
    return json.loads(request.content)


async def test_disabled_returns_degraded_without_network() -> None:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_payload(request))
        return _chat(_verdict_json())

    router = _router(handler, enabled=False)
    verdict = await router.analyze("привет", chat_id=1)

    assert calls == []
    assert verdict.degraded is True
    assert verdict.reason == "disabled"
    assert verdict.verdict is not VerdictAction.ALLOW


async def test_happy_path_allow_and_cache_hit() -> None:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_payload(request))
        return _chat(_verdict_json("allow", 12, 0.8, ["чисто"], ["r1"]))

    router = _router(handler)
    first = await router.analyze("Привет  МИР", chat_id=1)

    assert first.verdict is VerdictAction.ALLOW
    assert first.score == 12
    assert first.confidence == 0.8
    assert first.reasons == ["чисто"]
    assert first.rules == ["r1"]
    assert first.cached is False
    assert first.degraded is False
    assert len(calls) == 1

    # Другой регистр и пробелы -> тот же cache_key -> сеть не дёргается.
    second = await router.analyze("привет мир", chat_id=2)
    assert len(calls) == 1
    assert second.cached is True
    assert second.verdict is VerdictAction.ALLOW


async def test_low_confidence_escalates_to_strong() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = _payload(request)["model"]
        models.append(model)
        if model == "cheap":
            return _chat(_verdict_json("review", 40, 0.2))
        return _chat(_verdict_json("block", 90, 0.95, ["явное нарушение"]))

    router = _router(handler)
    verdict = await router.analyze("текст", chat_id=1)

    assert models == ["cheap", "strong"]
    assert verdict.verdict is VerdictAction.BLOCK
    assert verdict.model == "strong"
    assert verdict.score == 90


async def test_cheap_timeout_escalates_to_strong() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = _payload(request)["model"]
        models.append(model)
        if model == "cheap":
            raise httpx.ConnectTimeout("cheap timeout")
        return _chat(_verdict_json("allow", 5, 0.9))

    router = _router(handler)
    verdict = await router.analyze("текст", chat_id=1)

    # Дешёвая: один ретрай на таймаут -> 2 попытки; затем одна успешная strong.
    assert models == ["cheap", "cheap", "strong"]
    assert verdict.verdict is VerdictAction.ALLOW
    assert verdict.model == "strong"
    assert verdict.degraded is False


async def test_strong_timeout_degrades_to_review() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        model = _payload(request)["model"]
        if model == "cheap":
            return _chat(_verdict_json("review", 40, 0.1))
        raise httpx.ConnectTimeout("strong timeout")

    router = _router(handler)
    verdict = await router.analyze("текст", chat_id=1)

    assert verdict.degraded is True
    assert verdict.reason == "timeout"
    assert verdict.verdict is VerdictAction.REVIEW
    assert verdict.verdict is not VerdictAction.ALLOW


async def test_bad_json_degrades() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _chat("это не JSON")

    router = _router(handler)
    verdict = await router.analyze("текст", chat_id=1)

    assert verdict.degraded is True
    assert verdict.reason == "bad_json"
    assert verdict.verdict is VerdictAction.REVIEW


async def test_bad_json_cheap_escalates_and_succeeds() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = _payload(request)["model"]
        models.append(model)
        if model == "cheap":
            return _chat("{битый")
        return _chat(_verdict_json("allow", 8, 0.9))

    router = _router(handler)
    verdict = await router.analyze("текст", chat_id=1)

    assert models == ["cheap", "strong"]
    assert verdict.verdict is VerdictAction.ALLOW
    assert verdict.degraded is False


async def test_budget_exhausted_degrades_without_network() -> None:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(_payload(request))
        return _chat(_verdict_json("allow", 5, 0.9))

    router = _router(handler, budget=Budget(max_calls_per_day=1, max_tokens_per_call=400))
    first = await router.analyze("первый текст", chat_id=1)
    assert first.degraded is False
    assert len(calls) == 1

    # Другой текст -> мимо кеша, но бюджет уже исчерпан -> без сети.
    second = await router.analyze("второй текст", chat_id=1)
    assert second.degraded is True
    assert second.reason == "budget"
    assert len(calls) == 1


async def test_json_mode_fallback_on_400() -> None:
    seen: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _payload(request)
        has_format = "response_format" in payload
        seen.append(has_format)
        if has_format:
            return httpx.Response(400, json={"error": "response_format unsupported"})
        return _chat(_verdict_json("allow", 5, 0.9))

    router = _router(handler)
    verdict = await router.analyze("текст", chat_id=1)

    assert seen == [True, False]
    assert verdict.verdict is VerdictAction.ALLOW


def test_cache_key_normalization() -> None:
    assert cache_key("Привет  МИР") == cache_key("привет мир")
    assert cache_key("ＡＢＣ") == cache_key("abc")  # NFKC
    assert cache_key("те\u200bст") == cache_key("тест")  # zero-width
    assert cache_key("a\tb\nc") == cache_key("a b c")  # пробелы
    assert cache_key("один") != cache_key("два")


async def test_memory_cache_ttl_with_injected_now() -> None:
    clock = {"now": 1000.0}
    cache = MemoryVerdictCache(now=lambda: clock["now"])
    verdict = LLMVerdict(verdict=VerdictAction.ALLOW, score=1, confidence=0.9)

    await cache.set("k", verdict, ttl=10)
    assert await cache.get("k") == verdict

    clock["now"] = 1009.0
    assert await cache.get("k") == verdict

    clock["now"] = 1010.1
    assert await cache.get("k") is None


def test_build_messages_truncates_and_keeps_prompt() -> None:
    long_text = "я" * 5000
    messages = build_messages(long_text, max_chars=100)

    assert messages[0]["role"] == "system"
    assert messages[0]["content"] == SYSTEM_PROMPT
    user = messages[1]
    assert user["role"] == "user"
    assert len(user["content"]) <= 100
    assert user["content"].startswith("я")
    assert user["content"].endswith("…")

    short = build_messages("короткий текст", max_chars=100)
    assert short[1]["content"] == "короткий текст"


def test_config_from_env_defaults_and_validation() -> None:
    default = LLMConfig.from_env({})
    assert default.enabled is False
    assert default.base_url == ""
    assert default.model_cheap == ""

    # Включено, но нет base_url -> ошибка.
    with pytest.raises(ValueError):
        LLMConfig.from_env({"AI_ENABLED": "true", "AI_MODEL_CHEAP": "m"})
    # Включено, но нет model_cheap -> ошибка.
    with pytest.raises(ValueError):
        LLMConfig.from_env({"AI_ENABLED": "1", "AI_BASE_URL": BASE_URL})
    # Прямой конструктор тоже валидирует.
    with pytest.raises(ValueError):
        LLMConfig(enabled=True, base_url=BASE_URL)

    full = LLMConfig.from_env(
        {
            "AI_ENABLED": "1",
            "AI_BASE_URL": BASE_URL,
            "AI_API_KEY": "k",
            "AI_MODEL_CHEAP": "cheap",
            "AI_MODEL_STRONG": "strong",
            "AI_TIMEOUT_S": "3.5",
            "AI_MAX_CALLS_PER_DAY": "100",
            "AI_MAX_TOKENS_PER_CALL": "200",
            "AI_CACHE_TTL_S": "60",
            "AI_ESCALATE_BELOW": "0.4",
        }
    )
    assert full.enabled is True
    assert full.timeout_s == 3.5
    assert full.max_calls_per_day == 100
    assert full.max_tokens_per_call == 200
    assert full.cache_ttl_s == 60
    assert full.escalate_below == 0.4

    broken = LLMConfig.from_env({"AI_TIMEOUT_S": "abc", "AI_MAX_CALLS_PER_DAY": "x"})
    assert broken.timeout_s == 8.0
    assert broken.max_calls_per_day == 5000


def test_llm_verdict_rejects_allow_when_degraded() -> None:
    with pytest.raises(ValueError):
        LLMVerdict(verdict=VerdictAction.ALLOW, degraded=True, reason="budget")
    degraded = LLMVerdict(degraded=True, reason="disabled")
    assert degraded.verdict is VerdictAction.REVIEW
