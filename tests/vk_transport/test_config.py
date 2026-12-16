"""VK config: выключен по умолчанию, секреты скрыты, SQLite только общая."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.db.database import DEFAULT_DB_PATH, PROJECT_ROOT
from app.vk.config import (
    DEFAULT_DATABASE_PATH,
    ENV_ENABLED,
    ENV_FEED_WEBHOOK_SECRET,
    ENV_GROUP_ID,
    ENV_TOKEN,
    REDACTED,
    ConfigError,
    VKConfig,
    load_vk_config,
)


def test_disabled_by_default_without_env() -> None:
    config = load_vk_config({})
    assert config.enabled is False
    assert config.group_id is None
    assert config.token == ""
    assert config.feed_webhook_secret == ""
    assert config.database_path == PROJECT_ROOT / "data/bot.db"
    assert config.database_path == DEFAULT_DATABASE_PATH == DEFAULT_DB_PATH
    assert config.database_path.name != "vk.db"


def test_enabled_config_from_env() -> None:
    config = VKConfig.from_env(
        {
            ENV_ENABLED: "true",
            ENV_GROUP_ID: " 123456 ",
            ENV_TOKEN: " vk1.a.test-token ",
            ENV_FEED_WEBHOOK_SECRET: " feed-secret ",
            "DATABASE_PATH": "tmp/shared.db",
        }
    )
    assert config.enabled is True
    assert config.group_id == 123456
    assert config.token == "vk1.a.test-token"
    assert config.feed_webhook_secret == "feed-secret"
    assert config.database_path == PROJECT_ROOT / "tmp/shared.db"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", "да"])
def test_truthy_enabled_values(value: str) -> None:
    config = load_vk_config(
        {ENV_ENABLED: value, ENV_GROUP_ID: "42", ENV_TOKEN: "token"}
    )
    assert config.enabled is True


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "no", "off", "нет"])
def test_falsy_enabled_values(value: str) -> None:
    config = load_vk_config({ENV_ENABLED: value})
    assert config.enabled is False


@pytest.mark.parametrize("value", ["maybe", "2", "вкл"])
def test_invalid_enabled_value_raises(value: str) -> None:
    with pytest.raises(ConfigError, match=ENV_ENABLED):
        load_vk_config({ENV_ENABLED: value})


@pytest.mark.parametrize(
    ("env", "missing"),
    [
        ({ENV_ENABLED: "true", ENV_TOKEN: "token"}, ENV_GROUP_ID),
        ({ENV_ENABLED: "true", ENV_GROUP_ID: "42"}, ENV_TOKEN),
        ({ENV_ENABLED: "true"}, ENV_GROUP_ID),
    ],
)
def test_enabled_requires_group_and_token(env: dict[str, str], missing: str) -> None:
    with pytest.raises(ConfigError, match=missing):
        load_vk_config(env)


def test_disabled_allows_incomplete_config() -> None:
    config = load_vk_config({ENV_ENABLED: "false", ENV_GROUP_ID: "", ENV_TOKEN: ""})
    assert config.enabled is False
    assert config.group_id is None
    assert config.token == ""


@pytest.mark.parametrize(
    "value", ["0", "-1", "-100123", "abc", "1.5", "42,1", "1_2", "9223372036854775808"]
)
def test_invalid_group_id_raises(value: str) -> None:
    with pytest.raises(ConfigError, match=ENV_GROUP_ID):
        load_vk_config({ENV_GROUP_ID: value})


def test_direct_construction_validates_group_id() -> None:
    with pytest.raises(ConfigError, match=ENV_GROUP_ID):
        VKConfig(group_id=0)
    with pytest.raises(ConfigError, match=ENV_GROUP_ID):
        VKConfig(group_id=True)  # type: ignore[arg-type]


def test_direct_construction_requires_fields_when_enabled() -> None:
    with pytest.raises(ConfigError, match=ENV_TOKEN):
        VKConfig(enabled=True, group_id=42)
    config = VKConfig(enabled=True, group_id=42, token="token")
    assert config.enabled is True


def test_repr_redacts_secrets() -> None:
    config = VKConfig(
        enabled=True,
        group_id=42,
        token="super-secret-token",
        feed_webhook_secret="super-secret-feed",
    )
    text = repr(config)
    assert "super-secret-token" not in text
    assert "super-secret-feed" not in text
    assert REDACTED in text
    assert "token='<redacted>'" in text
    assert "feed_webhook_secret='<redacted>'" in text
    assert "super-secret-token" not in str(config)
    assert "super-secret-feed" not in str(config)


def test_repr_keeps_empty_secrets_empty() -> None:
    text = repr(VKConfig())
    assert REDACTED not in text
    assert "token=''" in text
    assert "feed_webhook_secret=''" in text


def test_errors_do_not_echo_secrets() -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_vk_config({ENV_ENABLED: "true", ENV_TOKEN: "secret-token-value"})
    assert "secret-token-value" not in str(exc_info.value)

    with pytest.raises(ConfigError) as exc_info:
        load_vk_config({ENV_TOKEN: "secret token value"})
    assert "secret" not in str(exc_info.value)

    with pytest.raises(ConfigError) as exc_info:
        load_vk_config({ENV_FEED_WEBHOOK_SECRET: "line1\nline2"})
    assert "line1" not in str(exc_info.value)


def test_token_with_whitespace_is_rejected() -> None:
    with pytest.raises(ConfigError, match=ENV_TOKEN):
        load_vk_config({ENV_TOKEN: "bad token"})


def test_database_path_uses_only_shared_env() -> None:
    config = load_vk_config(
        {
            "DATABASE_PATH": "tmp/common.db",
            "SHIELD_VK_DATABASE_PATH": "tmp/vk-only.db",
            "VK_DATABASE_PATH": "tmp/vk2.db",
            "SHIELD_VK_DB_PATH": "tmp/vk.db",
        }
    )
    assert config.database_path == PROJECT_ROOT / "tmp/common.db"


def test_blank_database_path_falls_back_to_shared_default() -> None:
    config = load_vk_config({"DATABASE_PATH": "   "})
    assert config.database_path == DEFAULT_DATABASE_PATH
    assert config.database_path == PROJECT_ROOT / "data/bot.db"


def test_absolute_database_path_is_preserved(tmp_path: Path) -> None:
    database_path = tmp_path / "common.db"
    assert load_vk_config({"DATABASE_PATH": str(database_path)}).database_path == database_path
