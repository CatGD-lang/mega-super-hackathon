"""Конфигурация LLM-роутера через OpenAI-совместимый агрегатор.

По умолчанию роутер выключен (`enabled=False`, переменная `AI_ENABLED`).
При `enabled=True` обязательны `base_url` и `model_cheap`, иначе конструктор
бросает `ValueError`: без адреса агрегатора и дешёвой модели работать нечем,
и молчаливая деградация тут была бы ошибкой конфигурации, а не штатным сбоем.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, model_validator

ENV_ENABLED = "AI_ENABLED"
ENV_BASE_URL = "AI_BASE_URL"
ENV_API_KEY = "AI_API_KEY"
ENV_MODEL_CHEAP = "AI_MODEL_CHEAP"
ENV_MODEL_STRONG = "AI_MODEL_STRONG"
ENV_TIMEOUT = "AI_TIMEOUT_S"
ENV_MAX_CALLS = "AI_MAX_CALLS_PER_DAY"
ENV_MAX_TOKENS = "AI_MAX_TOKENS_PER_CALL"
ENV_CACHE_TTL = "AI_CACHE_TTL_S"
ENV_ESCALATE = "AI_ESCALATE_BELOW"
ENV_BUDGET_USD = "AI_BUDGET_USD"
ENV_PRICE_PER_MTOK = "AI_PRICE_PER_MTOK"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "да"})


def _env_bool(source: Mapping[str, str], key: str, default: bool) -> bool:
    """Флаг из окружения: «1/true/yes/on» — истина, остальное — ложь."""
    raw = source.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUE_VALUES


def _env_float(source: Mapping[str, str], key: str, default: float) -> float:
    """Число из окружения; мусор и не числа дают `default`."""
    raw = source.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def _env_int(source: Mapping[str, str], key: str, default: int) -> int:
    """Целое из окружения; мусор даёт `default`. Дробное округляется вниз."""
    raw = source.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(float(raw.strip()))
    except (ValueError, OverflowError):
        return default


class LLMConfig(BaseModel):
    """Настройки роутера. Создаётся из окружения через `from_env`."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    enabled: bool = False
    base_url: str = ""
    api_key: str = ""
    model_cheap: str = ""
    model_strong: str = ""
    timeout_s: float = 8.0
    max_calls_per_day: int = 5000
    max_tokens_per_call: int = 400
    cache_ttl_s: int = 86400
    escalate_below: float = 0.55
    budget_usd: float = 0.0
    price_per_mtok: float = 0.0

    @model_validator(mode="after")
    def _check_required_when_enabled(self) -> LLMConfig:
        """При включении обязательны адрес агрегатора и дешёвая модель."""
        if self.enabled:
            missing = [name for name in ("base_url", "model_cheap") if not getattr(self, name).strip()]
            if missing:
                raise ValueError(
                    "AI Enabled: обязательны " + ", ".join(missing),
                )
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> LLMConfig:
        """Собрать конфиг из переменных окружения (любая может отсутствовать)."""
        source = os.environ if env is None else env
        return cls(
            enabled=_env_bool(source, ENV_ENABLED, False),
            base_url=(source.get(ENV_BASE_URL) or "").strip(),
            api_key=(source.get(ENV_API_KEY) or "").strip(),
            model_cheap=(source.get(ENV_MODEL_CHEAP) or "").strip(),
            model_strong=(source.get(ENV_MODEL_STRONG) or "").strip(),
            timeout_s=_env_float(source, ENV_TIMEOUT, 8.0),
            max_calls_per_day=_env_int(source, ENV_MAX_CALLS, 5000),
            max_tokens_per_call=_env_int(source, ENV_MAX_TOKENS, 400),
            cache_ttl_s=_env_int(source, ENV_CACHE_TTL, 86400),
            escalate_below=_env_float(source, ENV_ESCALATE, 0.55),
            budget_usd=_env_float(source, ENV_BUDGET_USD, 0.0),
            price_per_mtok=_env_float(source, ENV_PRICE_PER_MTOK, 0.0),
        )
