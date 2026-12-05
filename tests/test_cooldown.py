"""Троттлинг уведомлений: ключи, интервал, сброс."""

from __future__ import annotations

import pytest

from app.services.cooldown import Cooldown


class FakeClock:
    def __init__(self, value: float = 100.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def test_first_event_allowed_second_blocked() -> None:
    cooldown = Cooldown(interval=60, clock=FakeClock())
    assert cooldown.allow(("chat", "user")) is True
    assert cooldown.allow(("chat", "user")) is False


def test_event_allowed_after_interval() -> None:
    clock = FakeClock()
    cooldown = Cooldown(interval=60, clock=clock)
    assert cooldown.allow("key") is True
    clock.value += 60
    assert cooldown.allow("key") is True


def test_different_keys_are_independent() -> None:
    cooldown = Cooldown(interval=60, clock=FakeClock())
    assert cooldown.allow("a") is True
    assert cooldown.allow("b") is True


def test_zero_interval_disables_cooldown() -> None:
    cooldown = Cooldown(interval=0, clock=FakeClock())
    assert cooldown.allow("key") is True
    assert cooldown.allow("key") is True


def test_negative_interval_is_invalid() -> None:
    with pytest.raises(ValueError):
        Cooldown(interval=-1)


def test_purge_and_clear() -> None:
    clock = FakeClock()
    cooldown = Cooldown(interval=10, clock=clock)
    cooldown.allow("a")
    cooldown.allow("b")
    clock.value += 11
    assert cooldown.purge() == 2
    assert len(cooldown) == 0

    cooldown.allow("c")
    cooldown.clear()
    assert len(cooldown) == 0
