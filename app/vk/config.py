"""Конфигурация VK-процесса.

Локальный запуск читает ``config.py`` с fallback на окружение и включает VK
при наличии токена, если VK явно не отключён. При включении обязательны
положительный ``SHIELD_VK_GROUP_ID`` и ``SHIELD_VK_TOKEN``.

Отдельного пути к БД у VK нет: используется общий ``DATABASE_PATH`` (как у TG и
панели), по умолчанию ``data/bot.db``. Секреты не попадают в ``repr``/``str`` и
тексты ошибок.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

from app.db.database import DEFAULT_DB_PATH, PROJECT_ROOT
from app.utils.settings import DEFAULT_SITE_URL, ConfigError, load_local_config, local_value

ENV_ENABLED = "SHIELD_VK_ENABLED"
ENV_GROUP_ID = "SHIELD_VK_GROUP_ID"
ENV_TOKEN = "SHIELD_VK_TOKEN"
ENV_FEED_WEBHOOK_SECRET = "SHIELD_VK_FEED_WEBHOOK_SECRET"
ENV_DATABASE_PATH = "DATABASE_PATH"
VK_POLICY_KEYS = (
    "SHIELD_VK_CONVERSATION_PEERS", "SHIELD_VK_DIRECT_MESSAGES", "SHIELD_VK_COMMANDS",
    "SHIELD_VK_SELF_SERVICE",
    "SHIELD_VK_SHORTNAME", "SHIELD_VK_BRANDING_OWNER_ID", "SHIELD_VK_CSV_UPLOAD_HOST",
    "SHIELD_VK_MEDIA_CDN_HOSTS", "SHIELD_VK_MODERATION_GRANTS",
)

DEFAULT_DATABASE_PATH = DEFAULT_DB_PATH
REDACTED = "<redacted>"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "да"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", "нет"})

__all__ = [
    "DEFAULT_DATABASE_PATH",
    "ENV_DATABASE_PATH",
    "ENV_ENABLED",
    "ENV_FEED_WEBHOOK_SECRET",
    "ENV_GROUP_ID",
    "ENV_TOKEN",
    "REDACTED",
    "ConfigError",
    "VKConfig",
    "load_vk_config",
]


def _parse_bool(raw: str | None, key: str, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ConfigError(f"{key}: ожидается true/false")


def _parse_group_id(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if not text.isascii() or not text.isdecimal() or len(text) > 19:
        raise ConfigError("SHIELD_VK_GROUP_ID должен быть целым положительным числом")
    return int(text)


def _parse_database_path(raw: str | None) -> Path:
    text = (raw or "").strip()
    if not text:
        return DEFAULT_DATABASE_PATH
    path = Path(text).expanduser()
    return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()


def _validate_group_id(value: object) -> None:
    if value is None:
        return
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ConfigError("SHIELD_VK_GROUP_ID должен быть положительным ID сообщества")


@dataclass(frozen=True, slots=True)
class VKConfig:
    """Настройки VK-процесса. Собираются из окружения через :meth:`from_env`."""

    enabled: bool = False
    group_id: int | None = None
    token: str = field(default="", repr=False)
    feed_webhook_secret: str = field(default="", repr=False)
    database_path: Path = DEFAULT_DATABASE_PATH
    site_url: str = DEFAULT_SITE_URL

    def __post_init__(self) -> None:
        _validate_group_id(self.group_id)
        if any(char.isspace() for char in self.token):
            raise ConfigError("SHIELD_VK_TOKEN содержит пробельные символы")
        if "\r" in self.feed_webhook_secret or "\n" in self.feed_webhook_secret:
            raise ConfigError("SHIELD_VK_FEED_WEBHOOK_SECRET содержит перевод строки")
        if self.enabled:
            missing: list[str] = []
            if self.group_id is None:
                missing.append(ENV_GROUP_ID)
            if not self.token:
                missing.append(ENV_TOKEN)
            if missing:
                raise ConfigError(
                    "SHIELD_VK_ENABLED=true требует " + ", ".join(missing)
                )

    def __repr__(self) -> str:
        token = REDACTED if self.token else ""
        secret = REDACTED if self.feed_webhook_secret else ""
        return (
            f"VKConfig(enabled={self.enabled!r}, group_id={self.group_id!r}, "
            f"token={token!r}, feed_webhook_secret={secret!r}, "
            f"database_path={self.database_path!r})"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> VKConfig:
        """Собрать конфиг из окружения; ``env`` можно подменить в тестах."""
        source = os.environ if env is None else env
        return cls(
            enabled=_parse_bool(source.get(ENV_ENABLED), ENV_ENABLED, False),
            group_id=_parse_group_id(source.get(ENV_GROUP_ID)),
            token=(source.get(ENV_TOKEN) or "").strip(),
            feed_webhook_secret=(source.get(ENV_FEED_WEBHOOK_SECRET) or "").strip(),
            database_path=_parse_database_path(source.get(ENV_DATABASE_PATH)),
            site_url=(source.get("SITE_URL") or "").strip() or DEFAULT_SITE_URL,
        )


def load_vk_config(env: Mapping[str, str] | None = None) -> VKConfig:
    """Явный env используется как есть; обычный запуск читает и config.py."""
    if env is None:
        env = local_vk_values(load_local_config(), os.environ)
    return VKConfig.from_env(env)


def local_vk_values(module: ModuleType, env: Mapping[str, str]) -> dict[str, str]:
    keys = (ENV_ENABLED, ENV_GROUP_ID, ENV_TOKEN, ENV_FEED_WEBHOOK_SECRET, ENV_DATABASE_PATH, "SITE_URL")
    values = {key: value for key in (*keys, *VK_POLICY_KEYS)
              if (value := local_value(module, env, key))}
    if ENV_ENABLED not in values and ENV_TOKEN in values:
        values[ENV_ENABLED] = "true"
    return values
