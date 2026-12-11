"""Дедупликация повторных сообщений.

Один и тот же пользователь может отправить одинаковый текст несколько раз
подряд: флуд, дубли после сбоя клиента, повторная пересылка. Наказывать за
такие сообщения повторно не нужно.

Ключ — SHA-256 от ``chat_id``, ``user_id`` и нормализованного текста. TTL
задаёт, сколько секунд помнить отправку. Модуль не знает про Telegram и БД:
часы и хранилище инъектируются, поэтому его легко тестировать.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass, field

DEFAULT_DEDUP_TTL = 600  # 10 минут


def make_key(chat_id: int, user_id: int | None, normalized_text: str) -> str:
    """Стабильный ключ для пары (чат, автор, текст)."""
    payload = f"{chat_id}:{user_id}:{normalized_text}".encode()
    return hashlib.sha256(payload).hexdigest()


@dataclass(slots=True)
class DedupCache:
    """Память о недавно обработанных сообщениях с TTL.

    ``ttl <= 0`` отключает дедупликацию: полезно для тестов и для чатов,
    где повтор важнее экономии действий.
    """

    ttl: float = DEFAULT_DEDUP_TTL
    clock: Callable[[], float] = time.monotonic
    # Чистка не на каждом сообщении: скан словаря на каждый вызов — O(n)
    # при размере трафика за TTL. Просроченные записи всё равно не считаются
    # дублями, чистка нужна только чтобы память не росла.
    purge_interval: float = 60.0
    _seen: dict[str, float] = field(default_factory=dict)
    _last_purge: float = 0.0

    def is_duplicate(
        self,
        chat_id: int,
        user_id: int | None,
        normalized_text: str,
    ) -> bool:
        """True, если тот же текст уже был недавно у этого автора.

        Первое сообщение запоминается и возвращает False.
        """
        if self.ttl <= 0 or not normalized_text.strip():
            return False

        now = self.clock()
        key = make_key(chat_id, user_id, normalized_text)
        seen_at = self._seen.get(key)
        self._maybe_purge(now)
        if seen_at is not None and now - seen_at < self.ttl:
            return True

        self._seen[key] = now
        return False

    def _maybe_purge(self, now: float) -> None:
        if now - self._last_purge < self.purge_interval:
            return
        self._last_purge = now
        self.purge(now)

    def purge(self, now: float | None = None) -> int:
        """Удалить просроченные записи, вернуть их количество."""
        if not self._seen:
            return 0

        moment = self.clock() if now is None else now
        expired = [key for key, seen_at in self._seen.items() if moment - seen_at >= self.ttl]
        for key in expired:
            del self._seen[key]
        return len(expired)

    def clear(self) -> None:
        self._seen.clear()

    def __len__(self) -> int:
        return len(self._seen)
