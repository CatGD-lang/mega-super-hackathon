"""Настройки: приоритет config.py, fallback на окружение, понятные ошибки."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.utils.settings import ConfigError, load_settings


def make_config(**overrides: object) -> SimpleNamespace:
    values = {
        "BOT_TOKEN": "123456:test-token",
        "ALLOWED_CHAT_IDS": [],
        "LOG_LEVEL": "INFO",
        "LOG_FILE": "data/test.log",
        "DATABASE_PATH": "data/test.db",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_settings_from_config() -> None:
    settings = load_settings(make_config(ALLOWED_CHAT_IDS=[-1001, 42]), env={})
    assert settings.bot_token == "123456:test-token"
    assert settings.allowed_chat_ids == (-1001, 42)
    assert settings.log_level == "INFO"
    assert settings.log_file == Path("data/test.log")
    assert settings.database_path == Path("data/test.db")


def test_environment_is_fallback_when_config_is_empty() -> None:
    config = make_config(BOT_TOKEN="", ALLOWED_CHAT_IDS=[], LOG_LEVEL="")
    settings = load_settings(
        config,
        env={"BOT_TOKEN": "999:env-token", "ALLOWED_CHAT_IDS": "1, -1002;3", "LOG_LEVEL": "debug"},
    )
    assert settings.bot_token == "999:env-token"
    assert settings.allowed_chat_ids == (1, -1002, 3)
    assert settings.log_level == "DEBUG"


def test_database_path_from_environment() -> None:
    settings = load_settings(make_config(DATABASE_PATH=""), env={"DATABASE_PATH": "tmp/bot.db"})
    assert settings.database_path == Path("tmp/bot.db")


def test_config_wins_over_environment() -> None:
    settings = load_settings(
        make_config(ALLOWED_CHAT_IDS=[7]),
        env={"BOT_TOKEN": "999:env-token", "ALLOWED_CHAT_IDS": "1,2"},
    )
    assert settings.bot_token == "123456:test-token"
    assert settings.allowed_chat_ids == (7,)


def test_missing_token_raises_config_error() -> None:
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        load_settings(make_config(BOT_TOKEN=""), env={})


def test_invalid_token_format_raises_without_echoing_token() -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_settings(make_config(BOT_TOKEN="secret without colon"), env={})
    assert "secret" not in str(exc_info.value)


def test_bad_log_level_raises() -> None:
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        load_settings(make_config(LOG_LEVEL="TRACE"), env={})


def test_bool_is_not_a_valid_chat_id() -> None:
    with pytest.raises(ConfigError, match="целым числом"):
        load_settings(make_config(ALLOWED_CHAT_IDS=[True]), env={})


def test_non_numeric_env_chat_id_raises() -> None:
    with pytest.raises(ConfigError, match="не число"):
        load_settings(make_config(), env={"ALLOWED_CHAT_IDS": "1,abc"})
