"""Очередь ручной проверки: TTL и удаление записей."""

from __future__ import annotations

from app.services.review import ReviewQueue


class FakeClock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def test_add_and_get() -> None:
    clock = FakeClock()
    queue = ReviewQueue(ttl=60, clock=clock)
    item = queue.add(1, chat_id=-100, message_id=5, user_id=7, score=40)
    assert queue.get(1) == item
    assert len(queue) == 1


def test_item_expires_by_ttl() -> None:
    clock = FakeClock()
    queue = ReviewQueue(ttl=60, clock=clock)
    queue.add(1, chat_id=-100)

    clock.value += 59
    assert queue.get(1) is not None

    clock.value += 1
    assert queue.get(1) is None
    assert len(queue) == 0


def test_pop_removes_item() -> None:
    clock = FakeClock()
    queue = ReviewQueue(ttl=60, clock=clock)
    queue.add(1, chat_id=-100)
    assert queue.pop(1) is not None
    assert queue.pop(1) is None


def test_unknown_event_returns_none() -> None:
    assert ReviewQueue(clock=FakeClock()).get(42) is None


def test_readd_replaces_item() -> None:
    clock = FakeClock()
    queue = ReviewQueue(ttl=60, clock=clock)
    queue.add(1, chat_id=-100, score=30)
    clock.value += 10
    replaced = queue.add(1, chat_id=-100, score=90)
    assert queue.get(1) == replaced
    assert len(queue) == 1


def test_purge_expired() -> None:
    clock = FakeClock()
    queue = ReviewQueue(ttl=10, clock=clock)
    queue.add(1, chat_id=-100)
    queue.add(2, chat_id=-100)
    clock.value += 5
    queue.add(3, chat_id=-200)
    clock.value += 6
    assert queue.purge_expired() == 2
    assert len(queue) == 1
