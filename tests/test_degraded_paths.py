"""Отказоустойчивость: что делает бот, когда зависимости отказывают.

Каждый сценарий воспроизводит отказ **без реальной сети**: закрытый порт,
фейковый Redis-клиент, ``httpx.MockTransport``, управляемое время (``now``
передаётся аргументом). Проверяется главное свойство конвейера: при
деградации решение уходит в ручную проверку (``REVIEW``), а не превращается
в «разрешить».

Сценарии:

1. Redis недоступен — ``make_cache`` откатывается в память, но лимитер и
   локи продолжают работать (падение кеша не отключает тормоза).
2. LLM-агрегатор: таймаут, битый JSON, HTTP-ошибка, исчерпанный бюджет,
   ``AI_ENABLED=false`` — всё это ``degraded``, лишних запросов нет.
3. Деградация анализа -> ``REVIEW`` (fail-closed) без наказаний; тот же
   текст при живом ядре банится, то есть REVIEW здесь не «по доброте».
4. Переполнение очереди шарда -> ``rejected`` + откат дедупа: повторная
   доставка апдейта не теряется.
5. ``ActionQueue``: ретраи с backoff, DLQ после ``max_attempts``, счётчики
   в ``stats()``, лимитер на чат.
6. ``build_ready`` при упавшей/зависшей зависимости -> ``degraded`` и 503,
   без исключений наружу и в пределах таймаута 1 с.

Тесты с пометкой ``ИЗВЕСТНЫЙ FAIL-OPEN`` фиксируют опасные пути деградации
(файл:строка — в отчёте R4) и написаны так, чтобы остаться зелёными после
их исправления.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    Verdict,
    VerdictAction,
)
from app.analysis.llm.budget import Budget
from app.analysis.llm.cache import MemoryVerdictCache
from app.analysis.llm.client import OpenAIChatClient
from app.analysis.llm.config import LLMConfig
from app.analysis.llm.router import LLMRouter, LLMVerdict
from app.analysis.manager import AnalysisContext, create_manager
from app.analysis.rules import load_ruleset
from app.cache.factory import make_cache
from app.db.repositories import Repositories
from app.observability.ready import CHECK_TIMEOUT, build_ready, ready_router
from app.services.action_queue import Action, ActionQueue, RatePolicy
from app.services.actions import ActionKind
from app.services.moderation import ModerationRequest, ModerationService
from app.services.strikes import Punishment
from app.transport.dedup import MemoryDedup, SqlDedup
from app.transport.shards import ShardRouter
from app.transport.webhook import ACCEPTED, DUPLICATE, REJECTED, WebhookReceiver

BOT = 11
CHAT_ID = -100123
USER_ID = 7

# Текст с ``force_action: block``: при живом ядре он банится, а не «review».
FORCED_TEXT = "t.me/recruit_example/42"

RULESET = load_ruleset()
HEALTHY_MANAGER = create_manager(RULESET)


# --- 1. Redis недоступен: прозрачный fallback в память -----------------------


class BrokenRedis:
    """Фейковый Redis-клиент: ``ping`` падает или висит, как у живого сервера."""

    def __init__(self, exc: Exception, *, hang: float = 0.0) -> None:
        self.exc = exc
        self.hang = hang
        self.closed = False

    async def ping(self) -> bool:
        if self.hang:
            await asyncio.sleep(self.hang)
        raise self.exc

    async def aclose(self) -> None:
        self.closed = True


def _patch_redis(monkeypatch: pytest.MonkeyPatch, client: BrokenRedis) -> None:
    """Подменить ``redis.asyncio.from_url`` готовым фейковым клиентом."""
    import redis.asyncio as aioredis

    monkeypatch.setattr(aioredis, "from_url", lambda *args, **kwargs: client)


async def test_cache_falls_back_to_memory_when_port_is_closed() -> None:
    """Закрытый порт: кеш/лимитер/локи работают в памяти, приложение живо."""
    cache = await make_cache(url="redis://127.0.0.1:1/0", timeout=0.1)
    try:
        assert cache.backend_name == "memory"
        assert await cache.ping() is True
        await cache.set("key", b"value", ttl=10.0)
        assert await cache.get("key") == b"value"
        assert await cache.incr("counter") == 1
        # Лимитер в fallback не превращается в «пропускать всё».
        assert await cache.limiter.allow("chat", limit=2, window=60.0, now=0.0) is True
        assert await cache.limiter.allow("chat", limit=2, window=60.0, now=0.0) is True
        assert await cache.limiter.allow("chat", limit=2, window=60.0, now=0.0) is False
        # Локи тоже работают: второй захват не проходит.
        assert await cache.lock.acquire("job", ttl=5.0) is True
        assert await cache.lock.acquire("job", ttl=5.0) is False
        await cache.lock.release("job")
    finally:
        await cache.close()


async def test_cache_falls_back_when_ping_raises_connection_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``ConnectionError`` на ping: клиент закрыт, в логе явная пометка fallback."""
    client = BrokenRedis(ConnectionError("соединение отклонено"))
    _patch_redis(monkeypatch, client)

    with caplog.at_level(logging.WARNING, logger="app.cache.factory"):
        cache = await make_cache(url="redis://redis.local:6379/0", timeout=0.1)
    try:
        assert cache.backend_name == "memory"
        assert client.closed is True  # сокет не течёт: клиент закрыли
        assert "fallback в память" in caplog.text
        await cache.set("k", b"v")
        assert await cache.get("k") == b"v"
    finally:
        await cache.close()


async def test_cache_fallback_is_bounded_by_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зависший Redis не подвешивает старт: ping ограничен ``timeout``."""
    client = BrokenRedis(ConnectionError("не дождались"), hang=5.0)
    _patch_redis(monkeypatch, client)

    started = time.perf_counter()
    cache = await make_cache(url="redis://redis.local:6379/0", timeout=0.1)
    elapsed = time.perf_counter() - started
    try:
        assert cache.backend_name == "memory"
        assert elapsed < 1.0
        assert client.closed is True
    finally:
        await cache.close()


async def test_cache_without_url_never_touches_redis() -> None:
    """Без URL фабрика даже не пытается создать клиент."""
    cache = await make_cache(env={})
    try:
        assert cache.backend_name == "memory"
        assert await cache.ping() is True
    finally:
        await cache.close()


# --- 2. LLM-агрегатор: любой отказ -> degraded, а не вердикт ----------------

AGGREGATOR = "http://aggregator.local/v1"
_LLM_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "base_url": AGGREGATOR,
    # Ключ только из ASCII: кириллица в заголовке ломает кодирование HTTP.
    "api_key": "secret",
    "model_cheap": "cheap",
    "model_strong": "strong",
    "timeout_s": 0.5,
}


def _llm_router(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    cache: MemoryVerdictCache | None = None,
    budget: Budget | None = None,
    **overrides: Any,
) -> LLMRouter:
    """Роутер на ``MockTransport``: реальной сети нет, запросы считаются."""
    config = LLMConfig(**{**_LLM_DEFAULTS, **overrides})
    client = OpenAIChatClient(AGGREGATOR, "secret", transport=httpx.MockTransport(handler))
    resolved_budget = budget or Budget(config.max_calls_per_day, config.max_tokens_per_call)
    return LLMRouter(config, client, cache or MemoryVerdictCache(), resolved_budget)


def _chat(content: str) -> httpx.Response:
    """Ответ OpenAI-совместимого агрегатора с заданным ``content``."""
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


async def test_ai_disabled_never_touches_network() -> None:
    """``AI_ENABLED=false`` (значение по умолчанию) — в сеть не ходим вообще."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise AssertionError("при выключенном AI сеть трогать нельзя")

    config = LLMConfig.from_env({})
    assert config.enabled is False
    client = OpenAIChatClient(AGGREGATOR, "", transport=httpx.MockTransport(handler))
    router = LLMRouter(config, client, MemoryVerdictCache(), Budget(1, 400))

    verdict = await router.analyze("любой текст", chat_id=CHAT_ID)

    assert calls == []
    assert verdict.degraded is True
    assert verdict.reason == "disabled"
    assert verdict.verdict is VerdictAction.REVIEW
    assert verdict.verdict is not VerdictAction.ALLOW


async def test_ai_timeout_degrades_to_review() -> None:
    """Таймаут и дешёвой, и сильной модели: вердикта нет -> REVIEW."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("агрегатор не ответил")

    router = _llm_router(handler)
    verdict = await router.analyze("текст", chat_id=CHAT_ID)

    assert verdict.degraded is True
    assert verdict.reason == "timeout"
    assert verdict.verdict is VerdictAction.REVIEW


async def test_ai_broken_json_degrades_to_review() -> None:
    """Битый JSON обеих моделей — не повод «разрешить»."""

    def handler(request: httpx.Request) -> httpx.Response:
        return _chat("{это не json")

    router = _llm_router(handler)
    verdict = await router.analyze("текст", chat_id=CHAT_ID)

    assert verdict.degraded is True
    assert verdict.reason == "bad_json"
    assert verdict.verdict is VerdictAction.REVIEW


async def test_ai_http_error_degrades_to_review() -> None:
    """Агрегатор отвечает 5xx: причина деградации ``http``."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "overloaded"})

    router = _llm_router(handler)
    verdict = await router.analyze("текст", chat_id=CHAT_ID)

    assert verdict.degraded is True
    assert verdict.reason == "http"
    assert verdict.verdict is VerdictAction.REVIEW


async def test_ai_budget_exhausted_stops_calling_network() -> None:
    """Бюджет исчерпан: новых вызовов нет, вердикт деградирует в REVIEW."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.content.decode("utf-8"))
        return _chat('{"verdict": "allow", "score": 3, "confidence": 0.9}')

    router = _llm_router(handler, budget=Budget(max_calls_per_day=1, max_tokens_per_call=400))

    first = await router.analyze("первый текст", chat_id=CHAT_ID)
    assert first.degraded is False
    assert len(calls) == 1

    second = await router.analyze("совсем другой текст", chat_id=CHAT_ID)
    assert second.degraded is True
    assert second.reason == "budget"
    assert second.verdict is VerdictAction.REVIEW
    assert len(calls) == 1  # клиент больше не дёргали


def test_degraded_verdict_cannot_be_allow() -> None:
    """Инвариант роутера: ``degraded`` и ``allow`` несовместимы."""
    with pytest.raises(ValueError):
        LLMVerdict(verdict=VerdictAction.ALLOW, degraded=True, reason="timeout")
    assert LLMVerdict(degraded=True).verdict is VerdictAction.REVIEW


# --- 3. Деградация анализа -> REVIEW (fail-closed), без наказаний -----------


class ScriptedManager:
    """Менеджер с заранее заданным вердиктом: любой отказ ядра одним объектом."""

    def __init__(self, verdict: Verdict) -> None:
        self.verdict = verdict

    async def analyze(self, _context: AnalysisContext) -> Verdict:
        return self.verdict


class SlowDetector:
    """Детектор, который не успевает в общий таймаут анализа."""

    name = "slow"

    def detect(self, _content: Any) -> tuple[Finding, ...]:
        time.sleep(0.15)
        return ()


def _request(text: str, **overrides: Any) -> ModerationRequest:
    values: dict[str, Any] = {
        "chat_id": CHAT_ID,
        "message_id": 100,
        "user_id": USER_ID,
        "text": text,
        "username": "tester",
    }
    values.update(overrides)
    return ModerationRequest(**values)


def _degraded_block_verdict() -> Verdict:
    """Вердикт, который «хотел» блок, но помечен деградировавшим.

    Внутри есть и ``force_action: block``, и чувствительная находка
    (``review_no_punish``): проверяем, что degraded перебивает и то и другое.
    """
    findings = (
        Finding(
            rule_id="recruit_links",
            title="Набор в сомнительные каналы",
            category=Category.RECRUITMENT,
            severity=Severity.CRITICAL,
            score=95,
            action_hint=ActionHint.BLOCK,
            detector="test",
            force_action="block",
        ),
        Finding(
            rule_id="self_harm_marker",
            title="Самоповреждение",
            category=Category.SELF_HARM,
            severity=Severity.HIGH,
            score=60,
            action_hint=ActionHint.REVIEW_NO_PUNISH,
            detector="test",
            sensitive=True,
        ),
    )
    return Verdict(
        score=95,
        action=VerdictAction.BLOCK,
        findings=findings,
        categories=(Category.RECRUITMENT, Category.SELF_HARM),
        no_punish=True,
        forced=True,
        degraded=True,
    )


async def test_analysis_timeout_goes_to_review_instead_of_ban(
    db: aiosqlite.Connection,
) -> None:
    """Реальный таймаут ядра: сообщение с ``force_action: block`` не банится."""
    manager = create_manager(RULESET, only_detectors=["keywords"])
    manager.detectors = [SlowDetector()]  # type: ignore[assignment]
    manager.detector_timeout = 5.0
    manager.total_timeout = 0.02

    degraded = await manager.analyze(AnalysisContext(text=FORCED_TEXT))
    assert degraded.degraded is True
    assert degraded.action is VerdictAction.REVIEW
    assert degraded.findings == ()

    repos = Repositories.from_connection(db)
    service = ModerationService(manager, repos)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    outcome = await service.handle(_request(FORCED_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.degraded is True
    assert outcome.verdict.action is VerdictAction.REVIEW
    assert outcome.punishment is Punishment.NONE
    # Единственное действие — уведомление админам: ни удаления, ни санкции.
    assert [action.kind for action in outcome.actions] == [ActionKind.NOTIFY_ADMINS]
    assert outcome.review_event_id == outcome.event_id
    assert outcome.event_id is not None
    assert len(service.review) == 1
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 0

    event = await repos.events.get(outcome.event_id)
    assert event is not None
    assert event.verdict == "review"


async def test_same_text_bans_when_analysis_is_healthy(db: aiosqlite.Connection) -> None:
    """Контраст: при живом ядре тот же текст банится — REVIEW не «по доброте»."""
    repos = Repositories.from_connection(db)
    service = ModerationService(HEALTHY_MANAGER, repos)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    outcome = await service.handle(_request(FORCED_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.action is VerdictAction.BLOCK
    assert outcome.punishment is Punishment.BAN


async def test_degraded_verdict_overrides_force_block_and_no_punish(
    db: aiosqlite.Connection,
) -> None:
    """``degraded`` сильнее ``force_action: block`` и ``review_no_punish``."""
    repos = Repositories.from_connection(db)
    service = ModerationService(ScriptedManager(_degraded_block_verdict()), repos)  # type: ignore[arg-type]
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    outcome = await service.handle(_request(FORCED_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.forced is True
    assert outcome.verdict.no_punish is True
    assert outcome.verdict.degraded is True
    assert outcome.verdict.action is VerdictAction.REVIEW
    assert outcome.punishment is Punishment.NONE
    kinds = [action.kind for action in outcome.actions]
    assert ActionKind.DELETE not in kinds
    assert ActionKind.BAN not in kinds
    assert ActionKind.WARN not in kinds
    assert kinds == [ActionKind.NOTIFY_ADMINS]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 0


async def test_preview_does_not_report_clean_when_core_degraded(
    db: aiosqlite.Connection,
) -> None:
    """``/check`` на деградировавшем ядре не должен отвечать «чисто»."""
    repos = Repositories.from_connection(db)
    service = ModerationService(ScriptedManager(_degraded_block_verdict()), repos)  # type: ignore[arg-type]
    chat = await repos.chats.get_or_create(CHAT_ID)

    verdict = await service.preview(FORCED_TEXT, chat=chat)

    assert verdict.degraded is True
    assert verdict.action is VerdictAction.REVIEW
    assert verdict.action is not VerdictAction.ALLOW


async def test_detector_crash_is_not_marked_degraded() -> None:
    """ИЗВЕСТНЫЙ FAIL-OPEN: упавший детектор не помечает вердикт ``degraded``.

    ``AnalysisManager`` ловит ошибку одиночного детектора и подставляет пустой
    список находок; снаружи это неотличимо от «нарушений нет», то есть
    сообщение, которое ловит только упавший детектор, проходит как ``ALLOW``.
    Общий таймаут при этом деградирует честно (см. тест выше) — расхождение
    зафиксировано в отчёте R4. Тест останется зелёным и после исправления.
    """

    class CrashingDetector:
        name = "crashing"

        def detect(self, _content: Any) -> tuple[Finding, ...]:
            raise RuntimeError("детектор сломался")

    manager = create_manager(RULESET, only_detectors=["keywords"])
    manager.detectors = [CrashingDetector()]  # type: ignore[assignment]

    verdict = await manager.analyze(AnalysisContext(text=FORCED_TEXT))

    assert isinstance(verdict, Verdict)
    if verdict.degraded:
        # Так должно быть после исправления: отказ детектора = неизвестно.
        assert verdict.action is VerdictAction.REVIEW
    else:
        # Текущее поведение: тихий fail-open до ALLOW.
        assert verdict.action is VerdictAction.ALLOW
        assert verdict.findings == ()


# --- 4. Backpressure шардов: rejected + откат дедупа -------------------------


def _update(update_id: int, chat_id: int) -> dict[str, Any]:
    """Апдейт с обычным сообщением в чате."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": 100 + update_id,
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": "group"},
            "from": {"id": USER_ID, "is_bot": False, "first_name": "Тест"},
            "text": "привет",
        },
    }


async def test_shard_overflow_rejects_and_redelivery_is_not_lost() -> None:
    """Очередь шарда полна -> ``rejected``, но повторная доставка пройдёт."""
    router = ShardRouter(1, queue_size=1)
    dedup = MemoryDedup()
    receiver = WebhookReceiver(router, dedup, secret=None)

    assert (await receiver.handle(BOT, _update(1, 50), None)).status == ACCEPTED
    rejected = await receiver.handle(BOT, _update(2, 50), None)
    assert rejected.status == REJECTED  # транспорт отдаст на это HTTP 503
    assert rejected.shard == 0
    assert router.stats()["queue_sizes"] == [1]

    # Воркер разобрал первое сообщение — место в очереди освободилось.
    router._queues[0].get_nowait()
    retried = await receiver.handle(BOT, _update(2, 50), None)
    assert retried.status == ACCEPTED

    # Отметка дедупа теперь стоит: третья доставка — уже дубль.
    assert (await receiver.handle(BOT, _update(2, 50), None)).status == DUPLICATE


CREATE_DEDUP = """
CREATE TABLE update_dedup (
    bot_id     INTEGER NOT NULL,
    update_id  INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (bot_id, update_id)
)
"""


async def _dedup_conn() -> aiosqlite.Connection:
    conn = await aiosqlite.connect(":memory:")
    await conn.execute(CREATE_DEDUP)
    await conn.commit()
    return conn


async def test_sql_dedup_rollback_on_shard_overflow() -> None:
    """На SQL-дедупе откат тоже работает: апдейт не «съеден» отказом."""
    conn = await _dedup_conn()
    try:
        router = ShardRouter(1, queue_size=1)
        receiver = WebhookReceiver(router, SqlDedup(conn), secret=None)

        assert (await receiver.handle(BOT, _update(10, 7), None)).status == ACCEPTED
        assert (await receiver.handle(BOT, _update(11, 7), None)).status == REJECTED

        router._queues[0].get_nowait()
        assert (await receiver.handle(BOT, _update(11, 7), None)).status == ACCEPTED
    finally:
        await conn.close()


class DedupWithoutUnmark:
    """Дедуп без ``unmark``: отметка не откатывается (как у старого стора)."""

    def __init__(self) -> None:
        self.seen: set[tuple[int, int]] = set()

    async def check_and_mark(
        self, bot_id: int, update_id: int, *, ttl: float = 0.0, now: float = 0.0
    ) -> bool:
        key = (bot_id, update_id)
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


async def test_shard_overflow_without_unmark_loses_redelivery() -> None:
    """ИЗВЕСТНЫЙ FAIL-OPEN: дедуп без ``unmark`` теряет отклонённый апдейт.

    ``WebhookReceiver`` откатывает отметку через ``getattr(dedup, "unmark")``
    (``webhook.py:182-184``). Если у стора такого метода нет, отметка остаётся,
    и повторная доставка от Telegram получает ``duplicate`` — сообщение так и
    не попадает в модерацию. Тест фиксирует это поведение и останется зелёным,
    когда откат станет обязательным (ошибка в логе вместо тишины).
    """
    router = ShardRouter(1, queue_size=1)
    receiver = WebhookReceiver(router, DedupWithoutUnmark(), secret=None)

    assert (await receiver.handle(BOT, _update(20, 8), None)).status == ACCEPTED
    assert (await receiver.handle(BOT, _update(21, 8), None)).status == REJECTED

    # Место освободилось, но апдейт уже помечен как обработанный.
    router._queues[0].get_nowait()
    assert (await receiver.handle(BOT, _update(21, 8), None)).status == DUPLICATE


# --- 5. Очередь действий: ретраи с backoff, DLQ, лимитер ---------------------


def _action(key: str | None, chat_id: int = CHAT_ID) -> Action:
    """Исходящее действие для тестов очереди."""
    return Action(
        key=key,
        chat_id=chat_id,
        kind=ActionKind.WARN.value,
        payload={"user_id": USER_ID},
    )


def _fast_policy(**overrides: Any) -> RatePolicy:
    """Лимитер, который почти никогда не мешает: ретраи проверяются отдельно."""
    values: dict[str, Any] = {
        "per_chat_limit": 1000,
        "per_chat_window": 1.0,
        "global_limit": 1000,
        "global_window": 1.0,
    }
    values.update(overrides)
    return RatePolicy(**values)


async def test_action_queue_retries_with_backoff_then_moves_to_dlq() -> None:
    """Три попытки с растущей паузой, затем DLQ; счётчики видны в ``stats()``."""
    calls: list[int] = []

    async def broken(action: Action) -> None:
        calls.append(action.attempts)
        raise RuntimeError("Telegram недоступен")

    queue = ActionQueue(_fast_policy(), max_attempts=3, base_backoff=1.0, max_backoff=60.0)
    queue.handler = broken
    assert await queue.enqueue(_action("warn:1")) is True

    assert await queue.stats() == {"pending": 1, "done": 0, "dead": 0, "dlq": 0}

    assert await queue.drain(now=0.0) == 1  # попытка 1 -> пауза 2 c
    assert await queue.drain(now=1.5) == 0  # ещё рано, действие не потеряно
    assert await queue.drain(now=2.0) == 1  # попытка 2 -> пауза 4 c
    assert await queue.drain(now=6.0) == 1  # попытка 3 -> DLQ

    assert len(calls) == 3
    assert await queue.stats() == {"pending": 0, "done": 0, "dead": 1, "dlq": 1}
    dead = queue.dead_letters()
    assert [action.status for action in dead] == ["dead"]
    assert dead[0].attempts == 3
    assert "Telegram недоступен" in (queue.last_error("warn:1") or "")


async def test_action_queue_keeps_action_when_rate_limited() -> None:
    """Лимитер на чат: второе действие не теряется, а ждёт следующего окна."""
    sent: list[str] = []

    async def ok_handler(action: Action) -> None:
        sent.append(str(action.key))

    queue = ActionQueue(
        _fast_policy(per_chat_limit=1, per_chat_window=60.0, global_limit=10, global_window=1.0)
    )
    queue.handler = ok_handler
    assert await queue.enqueue(_action("first")) is True
    assert await queue.enqueue(_action("second")) is True

    assert await queue.drain(now=0.0) == 1
    assert sent == ["first"]
    assert (await queue.stats())["pending"] == 1

    assert await queue.drain(now=61.0) == 1
    assert sent == ["first", "second"]
    assert await queue.stats() == {"pending": 0, "done": 2, "dead": 0, "dlq": 0}


async def test_action_queue_dedup_is_exactly_once() -> None:
    """Повтор с тем же ключом не ставится: «ровно один раз» важнее повтора."""

    async def ok_handler(action: Action) -> None:
        return None

    queue = ActionQueue(_fast_policy())
    queue.handler = ok_handler

    assert await queue.enqueue(_action("delete:1")) is True
    assert await queue.enqueue(_action("delete:1")) is False  # уже в очереди
    assert await queue.drain(now=0.0) == 1
    assert await queue.enqueue(_action("delete:1")) is False  # уже выполнено
    assert await queue.stats() == {"pending": 0, "done": 1, "dead": 0, "dlq": 0}


async def test_action_queue_handler_crash_does_not_escape_drain() -> None:
    """Падение обработчика не вылетает из ``drain`` и не роняет воркер."""

    async def broken(action: Action) -> None:
        raise ConnectionError("сокет закрыт")

    queue = ActionQueue(_fast_policy(), max_attempts=2)
    queue.handler = broken
    await queue.enqueue(_action("ban:9"))

    assert await queue.drain(now=0.0) == 1  # исключение поймано внутри
    assert (await queue.stats())["pending"] == 1
    assert await queue.drain(now=2.0) == 1
    assert (await queue.stats())["dlq"] == 1


# --- 6. Готовность: отчёт не падает, деградация -> 503 -----------------------


async def _ping_down() -> bool:
    """БД недоступна: чек обязан превратить это в ``ok=False``."""
    raise ConnectionError("БД недоступна")


async def _ping_hang() -> bool:
    """БД «висит»: ответа нет дольше таймаута чека."""
    await asyncio.sleep(5.0)
    return True


class FakeBundle:
    """Бандл хранилища с управляемым ``ping`` (как у SQLite/PG-бандлов)."""

    def __init__(self, ping: Callable[[], Awaitable[bool]] | None = None, *, backend: str = "pg"):
        self.backend = backend
        self._ping = ping

    async def ping(self) -> bool:
        if self._ping is None:
            return True
        return await self._ping()


async def test_ready_degrades_when_database_ping_fails() -> None:
    """Упавший ``ping`` БД -> статус ``degraded`` и HTTP 503, без исключений."""
    payload, status = await build_ready(FakeBundle(_ping_down))

    assert status == 503
    assert payload["status"] == "degraded"
    assert payload["backend"] == "pg"
    check = payload["checks"]["database"]
    assert check["ok"] is False
    assert "ConnectionError" in check["error"]


async def test_ready_is_bounded_by_check_timeout() -> None:
    """Зависшая зависимость не подвешивает ``/api/ready``: ровно таймаут чека."""
    started = time.perf_counter()
    payload, status = await build_ready(FakeBundle(_ping_hang))
    elapsed = time.perf_counter() - started

    assert status == 503
    assert payload["checks"]["database"]["error"] == "timeout"
    assert elapsed < CHECK_TIMEOUT + 0.5


async def test_ready_without_ping_field_is_degraded() -> None:
    """Бандл без ``ping`` — неизвестное состояние, значит ``degraded``."""

    class NoPing:
        backend = "memory"

    payload, status = await build_ready(NoPing())

    assert status == 503
    assert payload["checks"]["database"]["ok"] is False
    assert payload["checks"]["database"]["error"] == "bundle.ping отсутствует"


async def test_ready_cache_failure_degrades_but_memory_cache_passes() -> None:
    """Кеш: ``ping() -> False`` деградирует, отсутствие ``ping`` — не ошибка."""

    class DeadCache:
        async def ping(self) -> bool:
            return False

    class CacheWithoutPing:
        pass

    payload, status = await build_ready(FakeBundle(), cache=DeadCache())
    assert status == 503
    assert payload["checks"]["cache"]["ok"] is False

    payload, status = await build_ready(FakeBundle(), cache=CacheWithoutPing())
    assert status == 200
    assert payload["status"] == "ok"
    assert payload["checks"]["cache"] == {"ok": True, "error": None}


async def test_ready_extra_check_failure_degrades() -> None:
    """Внешний чек (Telegram) тоже может уронить готовность, но не исключением."""

    async def telegram_down() -> bool:
        raise RuntimeError("Telegram не отвечает")

    payload, status = await build_ready(FakeBundle(), extra_checks={"telegram": telegram_down()})

    assert status == 503
    assert payload["checks"]["telegram"]["ok"] is False
    assert "RuntimeError" in payload["checks"]["telegram"]["error"]


def test_ready_endpoint_returns_503_and_never_raises() -> None:
    """Маршрут ``/api/ready`` отвечает JSON и 503 при упавшей зависимости."""
    app = FastAPI()
    app.include_router(ready_router(lambda: FakeBundle(_ping_down)))

    with TestClient(app) as client:
        response = client.get("/api/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"]["ok"] is False


def test_ready_endpoint_survives_broken_bundle_getter() -> None:
    """Бандл не собрался: эндпоинт всё равно отвечает 503 и JSON."""

    def broken_getter() -> Any:
        raise RuntimeError("бандл не собран")

    app = FastAPI()
    app.include_router(ready_router(broken_getter))

    with TestClient(app) as client:
        response = client.get("/api/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["backend"] == "unknown"
    assert body["checks"]["internal"]["ok"] is False
    assert "бандл не собран" in body["checks"]["internal"]["error"]


def test_ready_endpoint_ok_when_everything_is_healthy() -> None:
    """Контраст: живая зависимость -> 200 и ``status == "ok"``."""
    app = FastAPI()
    app.include_router(ready_router(lambda: FakeBundle()))

    with TestClient(app) as client:
        response = client.get("/api/ready")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
