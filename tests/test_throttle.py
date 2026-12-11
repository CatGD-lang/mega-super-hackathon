"""Антифлуд команд: окно на пару (чат, автор)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.middlewares.throttle import CallbackThrottleMiddleware, ThrottleMiddleware, event_key


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Handler:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, event: object, data: dict) -> str:
        self.calls += 1
        return "ok"


def make_event(*, chat_id: int = -1001, user_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=user_id),
    )


async def test_second_event_inside_window_is_dropped() -> None:
    clock = FakeClock()
    throttle = ThrottleMiddleware(interval=5, clock=clock)
    handler = Handler()
    event = make_event()

    assert await throttle(handler, event, {}) == "ok"
    assert await throttle(handler, event, {}) is None
    assert handler.calls == 1

    clock.now = 5.0
    assert await throttle(handler, event, {}) == "ok"
    assert handler.calls == 2


async def test_different_users_and_chats_are_independent() -> None:
    clock = FakeClock()
    throttle = ThrottleMiddleware(interval=5, clock=clock)
    handler = Handler()

    assert await throttle(handler, make_event(user_id=7), {}) == "ok"
    assert await throttle(handler, make_event(user_id=8), {}) == "ok"
    assert await throttle(handler, make_event(chat_id=-2002, user_id=7), {}) == "ok"
    assert handler.calls == 3


async def test_zero_interval_disables_throttling() -> None:
    throttle = ThrottleMiddleware(interval=0)
    handler = Handler()
    event = make_event()

    assert await throttle(handler, event, {}) == "ok"
    assert await throttle(handler, event, {}) == "ok"
    assert handler.calls == 2


def test_event_key_for_callback_query() -> None:
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(chat=SimpleNamespace(id=-1001)),
        data="review:keep:15",
    )
    assert event_key(callback) == (-1001, 7, "review:keep:15")


def test_event_key_of_message_has_no_callback_data() -> None:
    assert event_key(make_event()) == (-1001, 7, None)


def test_event_key_without_chat_or_user() -> None:
    assert event_key(SimpleNamespace()) is None


async def test_callback_throttle_answers_dropped_press() -> None:
    clock = FakeClock()
    throttle = CallbackThrottleMiddleware(interval=5, clock=clock)
    handler = Handler()
    answered: list[str] = []

    async def answer(text: str | None = None) -> None:
        answered.append(text or "")

    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=7),
        message=SimpleNamespace(chat=SimpleNamespace(id=-1001)),
        data="review:keep:15",
        answer=answer,
    )

    assert await throttle(handler, callback, {}) == "ok"
    assert await throttle(handler, callback, {}) is None
    assert handler.calls == 1
    assert answered == [""]


async def test_callback_throttle_allows_other_buttons() -> None:
    clock = FakeClock()
    throttle = CallbackThrottleMiddleware(interval=5, clock=clock)
    handler = Handler()

    def make(data: str) -> SimpleNamespace:
        return SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            message=SimpleNamespace(chat=SimpleNamespace(id=-1001)),
            data=data,
        )

    assert await throttle(handler, make("review:keep:15"), {}) == "ok"
    assert await throttle(handler, make("review:delete:15"), {}) == "ok"
    assert handler.calls == 2


def test_admin_router_throttles_review_callbacks() -> None:
    from app.handlers.admin import build_router

    router = build_router()
    middlewares = list(router.callback_query.middleware)
    assert any(isinstance(item, CallbackThrottleMiddleware) for item in middlewares)


def test_invalid_settings() -> None:
    with pytest.raises(ValueError):
        ThrottleMiddleware(interval=-1)
    with pytest.raises(ValueError):
        ThrottleMiddleware(max_keys=0)
