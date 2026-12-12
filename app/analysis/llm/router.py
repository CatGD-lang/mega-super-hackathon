"""LLM-роутер: вердикт через агрегатор с кешем, бюджетом и эскалацией.

Маршрут `analyze`:
1. Роутер выключен — `degraded=True, reason="disabled"`; вызывающий код
   уходит в детерминированные эвристики (fail-closed).
2. Кеш по `cache_key(text)` — попадание отдаётся с `cached=True`.
3. Бюджет исчерпан — `degraded=True, reason="budget"`, без сетевых вызовов.
4. Дешёвая модель; JSON парсится в `LLMVerdict`.
5. Низкая уверенность или ошибка/таймаут/битый JSON дешёвой модели —
   эскалация на сильную. Ошибка сильной — `degraded` с причиной.
6. Успех (любой модели) кладётся в кеш.

ВАЖНО: `degraded=True` всегда означает «вердикт не получен, решает
эвристика или ручная проверка». Такой вердикт никогда не «разрешает»
сообщение — его `verdict` не бывает `allow`, по умолчанию это `review`.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field, replace

import httpx

from app.analysis.base import VerdictAction
from app.analysis.llm.budget import Budget
from app.analysis.llm.cache import VerdictCache, cache_key
from app.analysis.llm.client import OpenAIChatClient
from app.analysis.llm.config import LLMConfig
from app.analysis.llm.prompt import build_messages

logger = logging.getLogger(__name__)

MAX_SCORE = 100
_TOKENS_PER_CHAR = 4  # грубая оценка токенов для бюджета


class LLMResponseError(Exception):
    """Ответ модели не является валидным вердиктом (битый JSON/поля)."""

    def __init__(self, reason: str = "bad_json") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class LLMVerdict:
    """Вердикт модели. При `degraded=True` `verdict` не бывает `allow`."""

    verdict: VerdictAction = VerdictAction.REVIEW
    score: int = 0
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)
    model: str = ""
    cached: bool = False
    degraded: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        if not 0 <= self.score <= MAX_SCORE:
            raise ValueError(f"score вне 0..{MAX_SCORE}: {self.score}")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"confidence вне 0..1: {self.confidence}")
        if self.degraded and self.verdict is VerdictAction.ALLOW:
            raise ValueError("деградированный вердикт не может быть allow")


def _clamp_score(value: float) -> int:
    return max(0, min(MAX_SCORE, int(round(value))))


def _clamp_confidence(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


class LLMRouter:
    """Оркестратор вызовов модели, кеша и бюджета."""

    def __init__(
        self,
        config: LLMConfig,
        client: OpenAIChatClient,
        cache: VerdictCache,
        budget: Budget,
    ) -> None:
        self.config = config
        self.client = client
        self.cache = cache
        self.budget = budget

    async def analyze(self, text: str, *, chat_id: int, now: float | None = None) -> LLMVerdict:
        """Вернуть вердикт модели или деградированный вердикт-заглушку."""
        ts = time.time() if now is None else now

        if not self.config.enabled:
            return LLMVerdict(degraded=True, reason="disabled")

        key = cache_key(text)
        hit = await self.cache.get(key)
        if hit is not None:
            return replace(hit, cached=True)

        if not await self.budget.admit(ts):
            return LLMVerdict(degraded=True, reason="budget")

        messages = build_messages(text)
        try:
            cheap = await self._invoke(self.config.model_cheap, messages, ts)
        except Exception as exc:  # noqa: BLE001 - любая ошибка дешёвой -> эскалация
            return await self._escalate(messages, key, ts, self._classify(exc))

        if cheap.confidence < self.config.escalate_below:
            return await self._escalate(messages, key, ts, "low_confidence")

        await self.cache.set(key, cheap, self.config.cache_ttl_s)
        return cheap

    async def _escalate(
        self, messages: list[dict[str, str]], key: str, ts: float, cheap_reason: str
    ) -> LLMVerdict:
        """Эскалация на сильную модель; её ошибка — `degraded` с причиной."""
        if not self.config.model_strong:
            return LLMVerdict(degraded=True, reason=cheap_reason, model=self.config.model_cheap)
        try:
            strong = await self._invoke(self.config.model_strong, messages, ts)
        except Exception as exc:  # noqa: BLE001 - недоступность сильной -> degraded
            return LLMVerdict(
                degraded=True, reason=self._classify(exc), model=self.config.model_strong
            )
        await self.cache.set(key, strong, self.config.cache_ttl_s)
        return strong

    async def _invoke(self, model: str, messages: list[dict[str, str]], ts: float) -> LLMVerdict:
        """Один вызов модели + учёт токенов + парсинг JSON в вердикт."""
        content = await self.client.complete(
            messages,
            model=model,
            max_tokens=self.config.max_tokens_per_call,
            timeout=self.config.timeout_s,
        )
        await self.budget.charge(max(1, len(content) // _TOKENS_PER_CHAR), ts)
        return self._parse(content, model)

    def _parse(self, content: str, model: str) -> LLMVerdict:
        """Разобрать ответ модели; любое отклонение — `LLMResponseError`."""
        try:
            data = json.loads(content)
        except (json.JSONDecodeError, TypeError) as exc:
            raise LLMResponseError("bad_json") from exc
        if not isinstance(data, dict):
            raise LLMResponseError("bad_json")
        try:
            verdict = VerdictAction(str(data.get("verdict", "")).strip().lower())
        except ValueError as exc:
            raise LLMResponseError("bad_json") from exc
        try:
            score = _clamp_score(float(data.get("score", 0)))
            confidence = _clamp_confidence(float(data.get("confidence", 0.0)))
            reasons = [str(item) for item in (data.get("reasons") or [])]
            rules = [str(item) for item in (data.get("rules") or [])]
        except (TypeError, ValueError) as exc:
            raise LLMResponseError("bad_json") from exc
        return LLMVerdict(
            verdict=verdict,
            score=score,
            confidence=confidence,
            reasons=reasons,
            rules=rules,
            model=model,
        )

    @staticmethod
    def _classify(exc: Exception) -> str:
        """Причина деградации: timeout / bad_json / http."""
        if isinstance(exc, httpx.TimeoutException):
            return "timeout"
        if isinstance(exc, LLMResponseError):
            return exc.reason
        return "http"

    async def aclose(self) -> None:
        """Закрыть HTTP-клиент."""
        await self.client.aclose()


def make_router(
    config: LLMConfig | None = None,
    *,
    client: OpenAIChatClient | None = None,
    cache: VerdictCache | None = None,
    budget: Budget | None = None,
) -> LLMRouter:
    """Фабрика роутера: недостающие зависимости собираются по умолчанию."""
    resolved = config or LLMConfig.from_env()
    resolved_client = client or OpenAIChatClient(
        resolved.base_url, resolved.api_key, default_timeout=resolved.timeout_s
    )
    resolved_cache = cache or _default_cache()
    resolved_budget = budget or Budget(
        resolved.max_calls_per_day,
        resolved.max_tokens_per_call,
        budget_usd=resolved.budget_usd,
        price_per_mtok=resolved.price_per_mtok,
    )
    if resolved.enabled and resolved.budget_usd > 0 and resolved.price_per_mtok <= 0:
        logger.warning(
            "AI_BUDGET_USD=%.2f, но AI_PRICE_PER_MTOK не задан: денежный лимит "
            "не действует (считаются только вызовы и токены)",
            resolved.budget_usd,
        )
    return LLMRouter(resolved, resolved_client, resolved_cache, resolved_budget)


def _default_cache() -> VerdictCache:
    from app.analysis.llm.cache import MemoryVerdictCache

    return MemoryVerdictCache()
