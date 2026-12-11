"""Единый opaque keyset-курсор для API и аналитики.

Формат — **стабильный контракт** (его читают PG-аналитика и фронтенд, менять
нельзя без согласования):

* ``encode_cursor(data)`` -> ``base64url`` без ``=``-паддинга от UTF-8 JSON
  с сортировкой ключей и без пробелов: ``json.dumps(data, sort_keys=True,
  separators=(",", ":"))``.
* ``decode_cursor(raw)`` — обратная операция; на любом мусоре (не строка,
  пустая строка, не-base64url, не-UTF-8, не JSON, не объект) возвращает
  ``None`` и **никогда не бросает**.
* ``encode_after(values)`` / ``decode_after(raw)`` — сахар для самого частого
  случая keyset-пагинации: кортеж значений последней строки. Кодируется как
  ``{"k": [...]}``, декодируется в ``list`` (или ``None``).

Курсор непрозрачен для клиента: бэкенд вправе поменять набор ключей
(``created_at``, ``id``, составной ключ) — это не ломает потребителей, пока
они просто передают строку назад.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

__all__ = ["decode_after", "decode_cursor", "encode_after", "encode_cursor"]


def encode_cursor(data: dict[str, Any]) -> str:
    """Закодировать произвольный словарь в opaque base64url-курсор."""
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    raw = payload.encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_cursor(raw: str | None) -> dict[str, Any] | None:
    """Декодировать курсор; любой мусор -> ``None`` (без исключений)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    # Возвращаем отброшенный при кодировании паддинг.
    padding = "=" * (-len(text) % 4)
    try:
        decoded = base64.urlsafe_b64decode(text + padding)
    except (binascii.Error, ValueError):
        return None
    try:
        document = decoded.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        data = json.loads(document)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def encode_after(values: tuple[Any, ...] | list[Any]) -> str:
    """Курсор из значений последней строки: ``{"k": [...]}``."""
    return encode_cursor({"k": list(values)})


def decode_after(raw: str | None) -> list[Any] | None:
    """Декодировать курсор ``{"k": [...]}`` в список; иначе ``None``."""
    data = decode_cursor(raw)
    if data is None:
        return None
    values = data.get("k")
    if not isinstance(values, list):
        return None
    return values
