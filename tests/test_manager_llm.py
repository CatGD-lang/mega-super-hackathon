"""Тесты LLM-эскалации в менеджере анализа и проброса `chat_id`.

Сеть не используется: либо фейковый роутер, либо настоящий `LLMRouter`
поверх `httpx.MockTransport`. Инварианты, которые проверяются:

- без роутера поведение менеджера идентично прежнему;
- роутер зовётся только в «неуверенной» зоне (review, не блок, не чёрный список);
- находки модели попадают в вердикт (`llm_findings`) и могут усилить действие;
- любой отказ модели (таймаут, битый JSON, исключение, бюджет) даёт `degraded`
  и вердикт не ниже `review`, а `analyze()` никогда не бросает исключений;
- `no_punish` сохраняется, вложенный вызов LLM не съедает общий таймаут;
- `chat_id` доходит до роутера из сервиса модерации (`handle` и `preview`).
"""

from __future__ import annotations

import asyncio
import time

import aiosqlite
import httpx

from app.analysis.base import VerdictAction
from app.analysis.llm.budget import Budget
from app.analysis.llm.cache import MemoryVerdictCache
from app.analysis.llm.client import OpenAIChatClient
from app.analysis.llm.config import LLMConfig
from app.analysis.llm.router import LLMRouter, LLMVerdict
from app.analysis.manager import AnalysisContext, create_manager, llm_findings
from app.analysis.rules import load_ruleset
from app.db.repositories import Repositories
from app.services.moderation import ModerationRequest, ModerationService

RULESET = load_ruleset()

CLEAN_TEXT = "Привет, как дела?"  # score 0, allow
REVIEW_TEXT = "Переходи в наш телеграм-канал"  # score 45, review
BLOCK_TEXT = "Вступайте t.me/+AbCdEfGhIj"  # score 80, block
FORCED_TEXT = "t.me/recruit_example"  # force_action: block
HELP_TEXT = "Думаю о суициде, жизнь не имеет смысла"  # review + no_punish
SPAM_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"

CHAT_ID = -100500
USER_ID = 7

BASE_URL = "http://agg.local/v1"


class FakeRouter:
    """Фейковый LLM-роутер: считает вызовы, отдаёт вердикт, задержку или сбой."""

    def __init__(
        self,
        answer: LLMVerdict | None = None,
        *,
        delay: float = 0.0,
        error: Exception | None = None,
    ) -> None:
        self.answer = (
            answer
            if answer is not None
            else LLMVerdict(verdict=VerdictAction.ALLOW, score=5, confidence=0.9, model="fake")
        )
        self.delay = delay
        self.error = error
        self.calls: list[tuple[str, int]] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    async def analyze(self, text: str, *, chat_id: int, now: float | None = None) -> LLMVerdict:
        self.calls.append((text, chat_id))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.answer


def manager(router: object | None = None, **overrides: object):
    """Менеджер с фейковым/настоящим роутером и обычными детекторами."""
    return create_manager(RULESET, llm_router=router, **overrides)  # type: ignore[arg-type]


def real_router(
    handler,
    *,
    budget: Budget | None = None,
    **overrides: object,
) -> LLMRouter:
    """Настоящий роутер поверх `MockTransport`: сетевых вызовов нет."""
    values: dict[str, object] = {
        "enabled": True,
        "base_url": BASE_URL,
        "api_key": "secret",
        "model_cheap": "cheap",
        "model_strong": "",
        "timeout_s": 1.0,
    }
    values.update(overrides)
    config = LLMConfig(**values)  # type: ignore[arg-type]
    client = OpenAIChatClient(
        config.base_url,
        config.api_key,
        transport=httpx.MockTransport(handler),
    )
    return LLMRouter(
        config,
        client,
        MemoryVerdictCache(),
        budget if budget is not None else Budget(10, 400),
    )


# --- 1. Без роутера поведение не меняется ------------------------------


async def test_without_router_behaviour_is_unchanged() -> None:
    plain = manager()
    explicit = manager(router=None)
    for text in (CLEAN_TEXT, REVIEW_TEXT, BLOCK_TEXT, FORCED_TEXT, HELP_TEXT, SPAM_TEXT):
        first = await plain.analyze(AnalysisContext(text=text))
        second = await explicit.analyze(AnalysisContext(text=text))
        assert (first.score, first.action, first.no_punish) == (
            second.score,
            second.action,
            second.no_punish,
        )
        assert [f.rule_id for f in first.findings] == [f.rule_id for f in second.findings]
        assert second.degraded is False
        assert not llm_findings(second)


# --- 2. Роутер зовётся только в «неуверенной» зоне ---------------------


async def test_clean_text_does_not_call_llm() -> None:
    router = FakeRouter()
    verdict = await manager(router).analyze(AnalysisContext(text=CLEAN_TEXT, chat_id=CHAT_ID))

    assert router.call_count == 0
    assert verdict.action is VerdictAction.ALLOW
    assert verdict.score == 0
    assert verdict.degraded is False


async def test_block_and_forced_do_not_call_llm() -> None:
    router = FakeRouter()
    mgr = manager(router)

    block = await mgr.analyze(AnalysisContext(text=BLOCK_TEXT, chat_id=CHAT_ID))
    forced = await mgr.analyze(AnalysisContext(text=FORCED_TEXT, chat_id=CHAT_ID))

    # Блок правил и чёрный список решены без модели: бюджет не тратим.
    assert block.action is VerdictAction.BLOCK
    assert forced.forced is True
    assert router.call_count == 0


async def test_review_zone_calls_llm_with_chat_id() -> None:
    router = FakeRouter()
    verdict = await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))

    assert router.call_count == 1
    text, chat_id = router.calls[0]
    assert chat_id == CHAT_ID
    assert "телеграм" in text
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.degraded is False


async def test_chatless_context_uses_anonymous_chat_id() -> None:
    router = FakeRouter()
    await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT))

    assert router.call_count == 1
    assert router.calls[0][1] == 0


# --- 3. Находки LLM влияют на вердикт ----------------------------------


async def test_llm_block_finding_is_merged_into_verdict() -> None:
    answer = LLMVerdict(
        verdict=VerdictAction.BLOCK,
        score=85,
        confidence=0.93,
        reasons=["склонение к переходу в канал"],
        rules=["recr_join_call"],
        model="fake-strong",
    )
    router = FakeRouter(answer)
    verdict = await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))

    found = llm_findings(verdict)
    assert len(found) == 1
    assert found[0].rule_id == "llm_block"
    assert found[0].detector == "llm"
    assert found[0].score == 85
    assert "склонение" in found[0].explain
    # Находка модели усилила review до блока.
    assert verdict.action is VerdictAction.BLOCK
    assert verdict.score >= 85
    assert verdict.degraded is False


async def test_llm_review_finding_reaches_review_threshold() -> None:
    # Модель сказала review, но со скромным score: слово модели важнее цифры.
    answer = LLMVerdict(verdict=VerdictAction.REVIEW, score=5, confidence=0.8, model="fake")
    verdict = await manager(FakeRouter(answer)).analyze(
        AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID)
    )

    found = llm_findings(verdict)
    assert len(found) == 1
    assert found[0].score >= RULESET.thresholds.review
    assert verdict.action is VerdictAction.REVIEW


async def test_llm_allow_does_not_weaken_rules() -> None:
    answer = LLMVerdict(verdict=VerdictAction.ALLOW, score=0, confidence=0.99, model="fake")
    router = FakeRouter(answer)
    verdict = await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))

    assert router.call_count == 1
    assert not llm_findings(verdict)
    # «Чисто» от модели не понижает находки правил.
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.score == 45
    assert verdict.degraded is False


# --- 4. Любой отказ LLM -> degraded, не ниже review --------------------


async def test_llm_timeout_degrades_to_review() -> None:
    router = FakeRouter(error=TimeoutError("llm timeout"))
    verdict = await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))

    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW
    # Находки правил сохраняются: админ видит, что сработало.
    assert "recr_join_call" in {f.rule_id for f in verdict.findings}


async def test_llm_exception_degrades_to_review() -> None:
    router = FakeRouter(error=RuntimeError("агрегатор недоступен"))
    verdict = await manager(router).analyze(AnalysisContext(text=SPAM_TEXT, chat_id=CHAT_ID))

    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW
    assert not llm_findings(verdict)


async def test_llm_bad_json_degrades_to_review() -> None:
    # Настоящий роутер: битый JSON дешёвой модели, сильной нет -> degraded.
    router = real_router(
        lambda request: httpx.Response(200, json={"choices": [{"message": {"content": "не JSON"}}]})
    )
    verdict = await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))

    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW
    assert not llm_findings(verdict)


async def test_llm_budget_exhausted_degrades_to_review() -> None:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url)})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    router = real_router(handler, budget=Budget(max_calls_per_day=0, max_tokens_per_call=400))
    verdict = await manager(router).analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))

    # Бюджет исчерпан: сеть не дёргается вовсе, вердикт degraded.
    assert calls == []
    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW


async def test_degraded_verdict_keeps_no_punish() -> None:
    router = FakeRouter(error=RuntimeError("boom"))
    verdict = await manager(router).analyze(AnalysisContext(text=HELP_TEXT, chat_id=CHAT_ID))

    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.no_punish is True
    assert "self_harm" in {f.rule_id for f in verdict.findings}


async def test_no_punish_survives_llm_block_answer() -> None:
    answer = LLMVerdict(verdict=VerdictAction.BLOCK, score=95, confidence=0.99, model="fake")
    router = FakeRouter(answer)
    verdict = await manager(router).analyze(AnalysisContext(text=HELP_TEXT, chat_id=CHAT_ID))

    # Модель нашла блок, но самоповреждение не наказывается.
    assert llm_findings(verdict)
    assert verdict.no_punish is True
    assert verdict.action is VerdictAction.REVIEW


# --- 5. Общий таймаут соблюдается --------------------------------------


async def test_slow_llm_is_cut_by_total_timeout() -> None:
    router = FakeRouter(delay=5.0)
    mgr = manager(router, total_timeout=0.5)

    started = time.monotonic()
    verdict = await mgr.analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))
    elapsed = time.monotonic() - started

    assert router.call_count == 1
    assert elapsed < 2.0
    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW


async def test_tiny_total_timeout_never_hangs() -> None:
    router = FakeRouter(delay=5.0)
    mgr = manager(router, total_timeout=0.05)

    started = time.monotonic()
    verdict = await mgr.analyze(AnalysisContext(text=REVIEW_TEXT, chat_id=CHAT_ID))
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.degraded is True


# --- 6. chat_id доходит до роутера из сервиса модерации ----------------


def build_service(
    db: aiosqlite.Connection, router: object
) -> tuple[ModerationService, Repositories]:
    repos = Repositories.from_connection(db)
    service = ModerationService(manager(router), repos)
    return service, repos


async def test_service_handle_passes_chat_id_to_context(db: aiosqlite.Connection) -> None:
    answer = LLMVerdict(verdict=VerdictAction.BLOCK, score=90, confidence=0.97, model="fake")
    router = FakeRouter(answer)
    service, repos = build_service(db, router)
    await repos.chats.get_or_create(CHAT_ID)

    request = ModerationRequest(
        chat_id=CHAT_ID,
        message_id=100,
        user_id=USER_ID,
        text=REVIEW_TEXT,
        username="tester",
    )
    outcome = await service.handle(request)

    assert router.call_count == 1
    passed_text, passed_chat_id = router.calls[0]
    assert passed_chat_id == CHAT_ID
    assert "телеграм" in passed_text
    assert outcome.verdict is not None
    assert outcome.verdict.score >= 90


async def test_service_preview_passes_chat_id(db: aiosqlite.Connection) -> None:
    router = FakeRouter()
    service, repos = build_service(db, router)
    chat = await repos.chats.get_or_create(CHAT_ID)

    verdict = await service.preview(REVIEW_TEXT, chat=chat)

    assert router.call_count == 1
    assert router.calls[0][1] == CHAT_ID
    assert "телеграм" in router.calls[0][0]
    assert verdict.action is VerdictAction.REVIEW
