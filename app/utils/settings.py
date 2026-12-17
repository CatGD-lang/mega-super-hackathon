"""Загрузка и валидация настроек.

Токен и ID чатов лежат в `config.py` (не коммитится). Если значение
пустое, берём переменную окружения — удобно для CI и запуска на сервере.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import ModuleType

LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
DEFAULT_LOG_FILE = Path("data/bot.log")
DEFAULT_DB_PATH = Path("data/bot.db")
# Через сколько секунд бот удаляет свои служебные сообщения в чате; 0 — не удалять.
DEFAULT_NOTICE_TTL = 60
DEFAULT_SITE_URL = "http://127.0.0.1:8090/"


class ConfigError(ValueError):
    """Настройки отсутствуют или заполнены неверно."""


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str = field(repr=False)
    allowed_chat_ids: tuple[int, ...]
    log_level: str = "INFO"
    log_file: Path = DEFAULT_LOG_FILE
    database_path: Path = DEFAULT_DB_PATH
    notice_ttl: int = DEFAULT_NOTICE_TTL
    # Адрес панели, который бот присылает в ЛС вместе с кодом подключения.
    site_url: str = DEFAULT_SITE_URL


def load_local_config() -> ModuleType:
    try:
        import config  # noqa: PLC0415 - локальный файл, может отсутствовать
    except ModuleNotFoundError as exc:
        if exc.name != "config":
            raise
        return ModuleType("config")
    except SyntaxError as exc:
        raise ConfigError(f"синтаксическая ошибка в config.py (строка {exc.lineno})") from None
    return config


def _describe_source(module: ModuleType) -> str:
    """Путь и состояние файла на диске — чтобы отличить несохранённый буфер."""
    path = Path(getattr(module, "__file__", "config.py"))
    try:
        stat = path.stat()
    except OSError:
        return str(path)
    changed = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    return f"{path} (на диске: {stat.st_size} байт, изменён {changed})"


def local_value(module: ModuleType, env: Mapping[str, str], key: str) -> str:
    raw = getattr(module, key, None)
    value = "" if raw is None else str(raw).strip()
    return value or env.get(key, "").strip()


def _read_token(module: ModuleType, env: Mapping[str, str]) -> str:
    token = local_value(module, env, "BOT_TOKEN")
    if not token:
        raise ConfigError(
            f"BOT_TOKEN пуст в {_describe_source(module)} и в окружении. "
            "Если токен уже вставлен в VS Code — нажми Ctrl+S, "
            "файл на диске ещё не обновлён"
        )
    bot_id, _, secret = token.partition(":")
    if (not bot_id.isascii() or not bot_id.isdecimal() or not secret
            or any(char.isspace() for char in token)):
        raise ConfigError("BOT_TOKEN имеет неверный формат")
    return token


def _parse_chat_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"ID чата должен быть целым числом, получено: {value!r}")
    if value == 0:
        raise ConfigError("ID чата не может быть 0")
    return value


def _read_chat_ids(module: ModuleType, env: Mapping[str, str]) -> tuple[int, ...]:
    raw = getattr(module, "ALLOWED_CHAT_IDS", None)
    if raw:
        if not isinstance(raw, (list, tuple, set)):
            raise ConfigError("ALLOWED_CHAT_IDS в config.py должен быть списком")
        return tuple(_parse_chat_id(item) for item in raw)

    raw_env = env.get("ALLOWED_CHAT_IDS", "").strip()
    if not raw_env:
        return ()
    parts = raw_env.replace(";", ",").split(",")
    parsed: list[int] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        try:
            number = int(part)
        except ValueError as exc:
            raise ConfigError(f"ALLOWED_CHAT_IDS: не число {part!r}") from exc
        parsed.append(_parse_chat_id(number))
    return tuple(parsed)


def _read_log_level(module: ModuleType, env: Mapping[str, str]) -> str:
    raw = str(getattr(module, "LOG_LEVEL", "") or env.get("LOG_LEVEL", "INFO")).upper()
    if raw not in LOG_LEVELS:
        raise ConfigError(f"LOG_LEVEL должен быть одним из {sorted(LOG_LEVELS)}")
    return raw


def _read_log_file(module: ModuleType, env: Mapping[str, str]) -> Path:
    raw = getattr(module, "LOG_FILE", None) or env.get("LOG_FILE") or DEFAULT_LOG_FILE
    return Path(raw)


def database_path_setting(module: ModuleType, env: Mapping[str, str]) -> Path:
    return Path(local_value(module, env, "DATABASE_PATH") or DEFAULT_DB_PATH).expanduser()


def _read_notice_ttl(module: ModuleType, env: Mapping[str, str]) -> int:
    raw = getattr(module, "NOTICE_TTL", None)
    if raw is None or raw == "":
        raw = env.get("NOTICE_TTL", "").strip()
    if raw == "":
        return DEFAULT_NOTICE_TTL
    if isinstance(raw, bool):
        raise ConfigError(f"NOTICE_TTL должен быть целым числом, получено: {raw!r}")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"NOTICE_TTL должен быть целым числом, получено: {raw!r}") from exc
    if value < 0:
        raise ConfigError("NOTICE_TTL не может быть отрицательным (0 — выключить)")
    return value


def _read_site_url(module: ModuleType, env: Mapping[str, str]) -> str:
    raw = str(getattr(module, "SITE_URL", "") or env.get("SITE_URL", "")).strip()
    return raw or DEFAULT_SITE_URL


def load_settings(
    config_module: ModuleType | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Собрать настройки и упасть с понятной ошибкой, а не молча стартовать."""
    module = config_module if config_module is not None else load_local_config()
    values = env if env is not None else os.environ
    return Settings(
        bot_token=_read_token(module, values),
        allowed_chat_ids=_read_chat_ids(module, values),
        log_level=_read_log_level(module, values),
        log_file=_read_log_file(module, values),
        database_path=database_path_setting(module, values),
        notice_ttl=_read_notice_ttl(module, values),
        site_url=_read_site_url(module, values),
    )
