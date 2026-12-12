"""Strict backend parser: ``SHIELD_STORE`` is resolved once, never guessed.

Covers the acceptance rules of card C1:

* unset/blank  -> ``sqlite`` (compatibility with the demo default);
* normalised ``sqlite``/``pg`` -> that value;
* any other non-blank value -> explicit ``ConfigError`` (no silent fallback);
* the environment is injectable and is never read at import time.
"""

from __future__ import annotations

import importlib
import os

import pytest

import app.db.backend as backend
from app.db.backend import (
    BACKENDS,
    ENV_STORE,
    PG,
    SQLITE,
    ConfigError,
    is_backend,
    normalize,
    parse_backend,
)
from app.utils import settings as settings_module


@pytest.mark.parametrize(
    "env",
    [
        {},
        {ENV_STORE: ""},
        {ENV_STORE: "   "},
        {ENV_STORE: "\t\n"},
        {"OTHER": "pg"},
    ],
)
def test_unset_or_blank_means_sqlite(env: dict[str, str]) -> None:
    assert parse_backend(env) == SQLITE


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sqlite", SQLITE),
        ("SQLITE", SQLITE),
        ("  sqlite  ", SQLITE),
        ("pg", PG),
        ("PG", PG),
        (" pg ", PG),
        ("\tPg\n", PG),
    ],
)
def test_known_values_are_normalised(raw: str, expected: str) -> None:
    assert parse_backend({ENV_STORE: raw}) == expected
    assert parse_backend({ENV_STORE: raw}) in BACKENDS


@pytest.mark.parametrize("raw", ["mysql", "postgres", "postgresql", "pg (demo)", "sqlit", "1"])
def test_unknown_non_blank_value_raises_config_error(raw: str) -> None:
    with pytest.raises(ConfigError) as err:
        parse_backend({ENV_STORE: raw})
    assert isinstance(err.value, ValueError)
    assert raw in str(err.value)
    assert ENV_STORE in str(err.value)


def test_injected_env_wins_over_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_STORE, "nonsense")
    # A bogus process env must not leak into an explicitly injected mapping.
    assert parse_backend({ENV_STORE: "pg"}) == PG
    assert parse_backend({}) == SQLITE


def test_process_env_is_used_when_no_mapping_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_STORE, " PG ")
    assert parse_backend() == PG
    monkeypatch.setenv(ENV_STORE, "")
    assert parse_backend() == SQLITE
    monkeypatch.setenv(ENV_STORE, "mysql")
    with pytest.raises(ConfigError):
        parse_backend()


def test_import_does_not_read_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.environ.get(ENV_STORE)
    try:
        monkeypatch.setenv(ENV_STORE, "nonsense")
        reloaded = importlib.reload(backend)  # must not raise
        assert reloaded.parse_backend({}) == SQLITE
        assert reloaded.parse_backend({ENV_STORE: "pg"}) == PG
    finally:
        if original is None:
            os.environ.pop(ENV_STORE, None)
        else:
            os.environ[ENV_STORE] = original


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("   ", None), (" PG ", PG), ("SQLite", SQLITE)],
)
def test_normalize_only_strips_and_lowers(value: str | None, expected: str | None) -> None:
    assert normalize(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("pg", True),
        (" SQLITE ", True),
        ("memory", False),
        ("", False),
        (None, False),
    ],
)
def test_is_backend_stays_inside_the_storage_domain(
    value: str | None, expected: bool
) -> None:
    assert is_backend(value) is expected


def test_config_error_is_the_startup_error_type() -> None:
    assert ConfigError is settings_module.ConfigError
    assert issubclass(ConfigError, ValueError)