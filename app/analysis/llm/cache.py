"""Кеш вердиктов по хэшу нормализованного текста.

Ключ не зависит от регистра, лишних пробелов, zero-width символов и
вариантов Юникода (NFKC): один и тот же по смыслу текст попадает в один и
тот же слот кеша. `MemoryVerdictCache` хранит записи в памяти с TTL и
принимает инъекцию `now` ради детерминированных тестов.
"""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.analysis.llm.router import LLMVerdict

# Zero-width, BOM и мягкий перенос не должны влиять на ключ.
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
_WHITESPACE_RE = re.compile(r"\s+", re.UNICODE)


def normalize_for_cache(text: str) -> str:
    """Каноническая форма текста для ключа кеша."""
    if not text:
        return ""
    value = unicodedata.normalize("NFKC", text)
    value = value.translate(_ZERO_WIDTH)
    value = value.casefold()
    return _WHITESPACE_RE.sub(" ", value).strip()


def cache_key(text: str) -> str:
    """SHA-256 от нормализованного текста (hex)."""
    normalized = normalize_for_cache(text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


class VerdictCache(Protocol):
    """Контракт кеша вердиктов. `ttl` — время жизни записи в секундах."""

    async def get(self, key: str) -> LLMVerdict | None:
        """Вернуть сохранённый вердикт или `None`, если записи нет/истекла."""
        ...

    async def set(self, key: str, verdict: LLMVerdict, ttl: float) -> None:
        """Сохранить вердикт на `ttl` секунд."""
        ...


class MemoryVerdictCache:
    """Кеш в памяти с TTL. `now` инъектируется для тестов."""

    def __init__(self, *, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._items: dict[str, tuple[LLMVerdict, float]] = {}

    async def get(self, key: str) -> LLMVerdict | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        verdict, expires_at = entry
        if self._now() >= expires_at:
            self._items.pop(key, None)
            return None
        return verdict

    async def set(self, key: str, verdict: LLMVerdict, ttl: float) -> None:
        self._items[key] = (verdict, self._now() + ttl)
