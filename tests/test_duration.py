"""Разбор сроков из команд модерации."""

from __future__ import annotations

import pytest

from app.utils.duration import (
    MAX_DURATION,
    MIN_DURATION,
    DurationError,
    DurationRangeError,
    parse_duration,
)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("1m", 60),
        ("30m", 30 * 60),
        ("2h", 2 * 3600),
        ("1d", 86400),
        ("1w", 7 * 86400),
        ("2d 3h", 2 * 86400 + 3 * 3600),
        ("2d3h", 2 * 86400 + 3 * 3600),
        ("1w 1d 1h 1m", 7 * 86400 + 86400 + 3600 + 60),
        ("90M", 90 * 60),
        ("  2H  ", 7200),
    ],
)
def test_latin_units(text: str, seconds: int) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("15м", 15 * 60),
        ("3ч", 3 * 3600),
        ("2д", 2 * 86400),
        ("1н", 7 * 86400),
        ("2д 3ч", 2 * 86400 + 3 * 3600),
        ("2д3ч", 2 * 86400 + 3 * 3600),
        ("1нед", 7 * 86400),
        ("5 мин", 300),
        ("2 дня", 2 * 86400),
        ("1н 2д 3ч 4м", 7 * 86400 + 2 * 86400 + 3 * 3600 + 4 * 60),
    ],
)
def test_russian_units(text: str, seconds: int) -> None:
    assert parse_duration(text) == seconds


def test_boundaries_are_inclusive() -> None:
    assert parse_duration("1m") == MIN_DURATION
    assert parse_duration("366d") == MAX_DURATION
    assert parse_duration("52w 2d") == MAX_DURATION


@pytest.mark.parametrize("text", ["0m", "0d", "0h 0m"])
def test_shorter_than_minute_is_range_error(text: str) -> None:
    with pytest.raises(DurationRangeError):
        parse_duration(text)


@pytest.mark.parametrize("text", ["367d", "53w", "9000h", "366d 1m", "99999999999d"])
def test_longer_than_366_days_is_range_error(text: str) -> None:
    with pytest.raises(DurationRangeError):
        parse_duration(text)


def test_huge_number_does_not_crash() -> None:
    with pytest.raises(DurationRangeError):
        parse_duration("9" * 6000 + "m")


@pytest.mark.parametrize(
    "text",
    ["", "   ", "30", "m", "abc", "2x", "1d 1d", "2h 1h", "1д 1день", "-5m", "1.5h", "2d,3h"],
)
def test_malformed_is_plain_duration_error(text: str) -> None:
    with pytest.raises(DurationError) as info:
        parse_duration(text)
    assert not isinstance(info.value, DurationRangeError)


def test_none_is_rejected() -> None:
    with pytest.raises(DurationError):
        parse_duration(None)  # type: ignore[arg-type]
