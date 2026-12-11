"""LLM-роутер вердиктов через OpenAI-совместимый агрегатор.

Пакет отделён от эвристик: вызывающий код (менеджер анализа) сначала
спрашивает роутер, а при `degraded=True` откатывается на правила. По
умолчанию роутер выключен (`AI_ENABLED=false`).
"""

from __future__ import annotations

from app.analysis.llm.config import LLMConfig
from app.analysis.llm.router import LLMRouter, LLMVerdict, make_router

__all__ = ["LLMConfig", "LLMRouter", "LLMVerdict", "make_router"]
