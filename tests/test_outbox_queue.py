"""Тесты очереди исходящих действий: лимиты, ретраи, DLQ, дедуп и воркер.

Время везде инъектируется через ``now=`` — ни одного ``sleep`` в ассертах,
кроме единственного теста воркера, где нужен реальный цикл событий.
"""

from __future__ import annotations

import asyncio

from app.services.action_queue import (
    Action,
    ActionQueue,
    RatePolicy,
    TokenBucket,
)

NOW = 1000.0


def policy(**overrides: float | int) -> RatePolicy:
    """Лимитер с большими лимитами по умолчанию, чтобы изолировать уровень."""
    params: dict[str, float | int] = {
        "per_chat_limit": 1000,
        "per_chat_window": 60.0,
        "global_limit": 1000,
        "global_window": 1.0,
    }
    params.update(overrides)
    return RatePolicy(**params)  # type: ignore[arg-type]


# --- TokenBucket ---------------------------------------------------------------


async def test_token_bucket_fractional_refill() -> None:
    bucket = TokenBucket(capacity=2, refill_per_sec=0.5, clock=lambda: 0.0)
    assert await bucket.try_take(2, now=0.0)
    # Ровно через 2 с накопится 1 токен: 2 (нехватка) / 0.5 (темп).
    assert await bucket.time_until(1, now=0.0) == 2.0
    # Через секунду дробный остаток 0.5 — токена ещё не хватает.
    assert not await bucket.try_take(1, now=1.0)
    assert await bucket.time_until(1, now=1.0) == 1.0
    # Ещё через полсекунды — 0.75, всё ещё мало.
    assert await bucket.time_until(1, now=1.5) == 0.5
    # К двухсекундной отметке токен набирается целиком.
    assert await bucket.try_take(1, now=2.0)
    assert await bucket.time_until(1, now=2.0) == 2.0


async def test_token_bucket_caps_at_capacity() -> None:
    bucket = TokenBucket(capacity=3, refill_per_sec=1.0, clock=lambda: 0.0)
    # Долгий простой не должен копить больше ёмкости.
    assert await bucket.try_take(3, now=100.0)
    assert await bucket.try_take(3, now=100.0) is False


# --- RatePolicy ----------------------------------------------------------------


async def test_per_chat_limit_rejects_21st_in_minute() -> None:
    limiter = policy(per_chat_limit=20, per_chat_window=60.0, global_limit=1000)
    for _ in range(20):
        assert (await limiter.admit(1, now=NOW)).allowed
    denied = await limiter.admit(1, now=NOW)
    assert not denied.allowed
    assert denied.reason == "per_chat"
    assert denied.retry_after > 0
    # Соседний чат лимитом не задет.
    assert (await limiter.admit(2, now=NOW)).allowed


async def test_global_limit_rejects_31st_per_second() -> None:
    limiter = policy(per_chat_limit=1000, global_limit=30, global_window=1.0)
    # Разные чаты, чтобы сработал именно глобальный уровень.
    for chat_id in range(30):
        assert (await limiter.admit(chat_id, now=5.0)).allowed
    denied = await limiter.admit(999, now=5.0)
    assert not denied.allowed
    assert denied.reason == "global"
    assert denied.retry_after > 0


# --- ActionQueue: порядок и drain ---------------------------------------------


async def test_drain_runs_in_enqueue_order() -> None:
    queue = ActionQueue(policy(), clock=lambda: 0.0)
    seen: list[str] = []

    async def handler(action: Action) -> None:
        seen.append(action.kind)

    assert await queue.enqueue(Action(key=None, chat_id=1, kind="first"))
    assert await queue.enqueue(Action(key=None, chat_id=1, kind="second"))
    assert await queue.enqueue(Action(key=None, chat_id=1, kind="third"))

    assert await queue.drain(handler, now=0.0) == 3
    assert seen == ["first", "second", "third"]
    stats = await queue.stats()
    assert stats["pending"] == 0 and stats["done"] == 3


async def test_drain_skips_not_before() -> None:
    queue = ActionQueue(policy(), clock=lambda: 0.0)
    ran: list[str] = []

    async def handler(action: Action) -> None:
        ran.append(action.kind)

    good = Action(key=None, chat_id=1, kind="now")
    later = Action(key=None, chat_id=1, kind="later", not_before=NOW + 10)
    await queue.enqueue(good)
    await queue.enqueue(later)

    assert await queue.drain(handler, now=NOW) == 1
    assert ran == ["now"]
    assert (await queue.stats())["pending"] == 1
    # До момента not_before действие не трогаем.
    assert await queue.drain(handler, now=NOW + 9) == 0
    assert await queue.drain(handler, now=NOW + 10) == 1
    assert ran == ["now", "later"]


async def test_drain_respects_rate_limit_and_keeps_pending() -> None:
    queue = ActionQueue(
        policy(per_chat_limit=1, per_chat_window=60.0, global_limit=100),
        clock=lambda: 0.0,
    )
    ran: list[str] = []

    async def handler(action: Action) -> None:
        ran.append(action.kind)

    await queue.enqueue(Action(key=None, chat_id=1, kind="a"))
    await queue.enqueue(Action(key=None, chat_id=1, kind="b"))

    assert await queue.drain(handler, now=0.0) == 1
    assert (await queue.stats())["pending"] == 1
    # 1/60 токена в секунду: за секунду не наберётся, токен вернётся к 100 с.
    assert await queue.drain(handler, now=1.0) == 0
    assert await queue.drain(handler, now=100.0) == 1
    assert ran == ["a", "b"]


# --- ActionQueue: ретраи и DLQ ------------------------------------------------


async def test_retry_backoff_uses_injected_now() -> None:
    queue = ActionQueue(policy(), max_attempts=5, base_backoff=1.0, clock=lambda: 0.0)

    async def boom(action: Action) -> None:
        raise RuntimeError("tg down")

    action = Action(key="retry", chat_id=1, kind="x")
    await queue.enqueue(action)

    await queue.drain(boom, now=NOW)
    assert action.attempts == 1
    assert action.status == "pending"
    # base * 2**attempts = 1 * 2**1 = 2 c после now.
    assert action.not_before == NOW + 2.0
    # Раньше назначенного времени повтор не идёт.
    assert await queue.drain(boom, now=NOW + 1.0) == 0
    # В момент not_before — повтор и новый backoff: base * 2**2 = 4 c.
    assert await queue.drain(boom, now=NOW + 2.0) == 1
    assert action.attempts == 2
    assert action.not_before == NOW + 2.0 + 4.0


async def test_dead_letter_after_max_attempts() -> None:
    queue = ActionQueue(policy(), max_attempts=3, base_backoff=1.0, clock=lambda: 0.0)

    async def boom(action: Action) -> None:
        raise RuntimeError("permanent")

    action = Action(key="dead", chat_id=1, kind="x")
    await queue.enqueue(action)

    await queue.drain(boom, now=0.0)  # attempts 1, not_before 2
    await queue.drain(boom, now=2.0)  # attempts 2, not_before 6
    assert action.status == "pending"
    await queue.drain(boom, now=6.0)  # attempts 3 == max -> dead
    assert action.status == "dead"
    assert action.attempts == 3

    assert queue.dead_letters() == [action]
    stats = await queue.stats()
    assert stats["dead"] == 1 and stats["dlq"] == 1 and stats["pending"] == 0
    # «Мёртвое» действие больше не исполняется.
    assert await queue.drain(boom, now=1000.0) == 0


# --- ActionQueue: дедуп и «ровно один раз» ------------------------------------


async def test_enqueue_dedup_by_key() -> None:
    queue = ActionQueue(policy(), clock=lambda: 0.0)
    assert await queue.enqueue(Action(key="same", chat_id=1, kind="x"))
    # Пока первое в pending — второй такой же ключ отклоняется.
    assert await queue.enqueue(Action(key="same", chat_id=2, kind="x")) is False


async def test_exactly_once_after_success() -> None:
    queue = ActionQueue(policy(), clock=lambda: 0.0)
    ran: list[str | None] = []

    async def handler(action: Action) -> None:
        ran.append(action.key)

    assert await queue.enqueue(Action(key="once", chat_id=1, kind="x"))
    assert await queue.drain(handler, now=0.0) == 1
    assert ran == ["once"]
    # Повторный enqueue успешного ключа — отказ, повторного запуска нет.
    assert await queue.enqueue(Action(key="once", chat_id=1, kind="x")) is False
    assert await queue.drain(handler, now=0.0) == 0
    assert ran == ["once"]
    # Действия без ключа не дедуплицируются.
    assert await queue.enqueue(Action(key=None, chat_id=1, kind="y"))
    assert await queue.enqueue(Action(key=None, chat_id=1, kind="y"))
    assert await queue.drain(handler, now=0.0) == 2


# --- ActionQueue: воркер и stop_event ----------------------------------------


async def test_worker_loop_processes_then_stops() -> None:
    queue = ActionQueue(policy(per_chat_limit=50, global_limit=500))
    stop = asyncio.Event()
    seen: list[str] = []

    async def handler(action: Action) -> None:
        seen.append(action.kind)
        if len(seen) >= 2:
            stop.set()

    await queue.enqueue(Action(key=None, chat_id=1, kind="a"))
    await queue.enqueue(Action(key=None, chat_id=1, kind="b"))

    await asyncio.wait_for(queue.worker_loop(handler, stop=stop, poll_interval=0.01), timeout=2.0)
    assert seen == ["a", "b"]


async def test_worker_loop_returns_immediately_when_stopped() -> None:
    queue = ActionQueue(policy())
    stop = asyncio.Event()
    stop.set()
    ran: list[str] = []

    async def handler(action: Action) -> None:
        ran.append(action.kind)

    await queue.enqueue(Action(key=None, chat_id=1, kind="ignored"))
    # Предустановленный stop: цикл не делает ни одного прохода.
    await asyncio.wait_for(queue.worker_loop(handler, stop=stop, poll_interval=0.01), timeout=2.0)
    assert ran == []
