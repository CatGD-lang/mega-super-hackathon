"""Дедупликация: одинаковый текст, разные авторы и TTL."""

from __future__ import annotations

from app.services.dedup import DedupCache


class FakeClock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def test_first_message_is_not_duplicate() -> None:
    cache = DedupCache(clock=FakeClock())
    assert cache.is_duplicate(1, 2, "текст") is False


def test_second_identical_message_is_duplicate() -> None:
    cache = DedupCache(clock=FakeClock())
    assert cache.is_duplicate(1, 2, "текст") is False
    assert cache.is_duplicate(1, 2, "текст") is True


def test_different_author_or_chat_is_not_duplicate() -> None:
    cache = DedupCache(clock=FakeClock())
    assert cache.is_duplicate(1, 2, "текст") is False
    assert cache.is_duplicate(1, 3, "текст") is False
    assert cache.is_duplicate(9, 2, "текст") is False


def test_duplicate_expires_by_ttl() -> None:
    clock = FakeClock()
    cache = DedupCache(ttl=60, clock=clock)
    assert cache.is_duplicate(1, 2, "текст") is False
    clock.value += 61
    assert cache.is_duplicate(1, 2, "текст") is False


def test_empty_text_is_ignored() -> None:
    cache = DedupCache(clock=FakeClock())
    assert cache.is_duplicate(1, 2, "   ") is False
    assert cache.is_duplicate(1, 2, "   ") is False


def test_ttl_zero_disables_cache() -> None:
    cache = DedupCache(ttl=0, clock=FakeClock())
    assert cache.is_duplicate(1, 2, "текст") is False
    assert cache.is_duplicate(1, 2, "текст") is False


def test_purge_and_clear() -> None:
    clock = FakeClock()
    cache = DedupCache(ttl=10, clock=clock)
    cache.is_duplicate(1, 2, "a")
    cache.is_duplicate(1, 2, "b")
    clock.value += 11
    assert cache.purge() == 2
    assert len(cache) == 0

    cache.is_duplicate(1, 2, "c")
    cache.clear()
    assert len(cache) == 0
