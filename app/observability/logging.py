"""JSON-логи с request-id и логгер медленных запросов.

``JsonFormatter`` пишет одну строку JSON на запись; ``configure_logging``
идемпотентна (повторный вызов не плодит обработчиков). ``SlowQueryLogger``
пишет ``event=slow_query`` для запросов дольше порога.

Секреты в лог не попадают: ``mask_secrets`` прогоняется по тексту сообщения,
по ``path`` (из URL вырезается query-строка и выносится в отдельное поле
``query`` уже под маской) и по сериализованному traceback.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from app.observability.context import current_request_id

# Поля ``extra``, которые попадают в JSON (прочее отбрасывается).
EXTRA_ALLOWLIST = frozenset(
    {
        "action",
        "backend",
        "chat_id",
        "duration_ms",
        "event",
        "method",
        "model",
        "outcome",
        "path",
        "query",
        "query_hash",
        "queue",
        "reason",
        "request_id",
        "route",
        "rows",
        "status",
        "update_id",
        "user_id",
    }
)

# Чем заменяется секрет в логе.
MASK = "***"

# Имена ключей, значения которых писать в лог нельзя. Порядок важен:
# более длинные варианты идут первыми, чтобы ``authorization`` не разобрался
# как ``auth``.
_SECRET_KEY_NAMES = (
    r"authorization|password|passwd|pwd|access[_-]?token|refresh[_-]?token"
    r"|session[_-]?id|api[_-]?key|apikey|token|secret|cookie|session|auth|dsn|key"
)

# ``key=value``, ``key: value``, ``"key": "value"`` — значение маскируется целиком.
# Кавычки сохраняются, чтобы JSON-фрагменты в сообщении остались читаемыми.
_SECRET_PAIR_RE = re.compile(
    r"(?P<head>(?<![A-Za-z0-9])(?P<q>[\"']?)(?:"
    + _SECRET_KEY_NAMES
    + r")(?P=q)\s*[:=]\s*(?P<vq>[\"']?))"
    r"(?P<value>[^\s,;&\"'}\]<>\\]+)",
    re.IGNORECASE,
)

# ``postgresql://user:pass@host/db`` → пароль скрывается, остальное остаётся.
_DSN_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<user>[^:/@\s]+):(?P<password>[^/\s]+)@"
)

# ``Authorization: Bearer <...>`` / ``Basic <...>`` — схема остаётся, креды скрываются.
_AUTH_SCHEME_RE = re.compile(
    r"(?P<scheme>\b(?:Bearer|Basic))\s+(?P<value>[A-Za-z0-9\-._~+/=]{4,})",
    re.IGNORECASE,
)

# Строка, похожая на утёкший токен (JWT, base64url-ключ) без имени ключа.
_TOKEN_LIKE_RE = re.compile(
    r"(?<![A-Za-z0-9._~+/%\-])[A-Za-z0-9._~+/%\-]{33,}(?![A-Za-z0-9._~+/%\-])"
)
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]{32,}$")
_TIMESTAMP_LIKE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]")
_HAS_LETTER_RE = re.compile(r"[A-Za-z]")
_HAS_DIGIT_RE = re.compile(r"\d")
_HAS_SEPARATOR_RE = re.compile(r"[-._~]")

_TEXT_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_HANDLER_MARKER = "_shield_observability"


def _mask_pair(match: re.Match[str]) -> str:
    """Оставить ``key=`` как было, значение заменить маской."""
    return f"{match.group('head')}{MASK}"


def _mask_dsn(match: re.Match[str]) -> str:
    """``scheme://user:pass@`` → ``scheme://user:***@``."""
    return f"{match.group('scheme')}{match.group('user')}:{MASK}@"


def _mask_auth_scheme(match: re.Match[str]) -> str:
    """``Bearer <токен>`` → ``Bearer ***``."""
    return f"{match.group('scheme')} {MASK}"


def _mask_token_like(match: re.Match[str]) -> str:
    """Замаскировать строку, похожую на токен, но не хэш и не метку времени."""
    value = match.group(0)
    if _HEX_ONLY_RE.match(value) or _TIMESTAMP_LIKE_RE.match(value):
        return value
    if not (_HAS_LETTER_RE.search(value) and _HAS_DIGIT_RE.search(value)):
        return value
    if not _HAS_SEPARATOR_RE.search(value):
        return value
    return MASK


def mask_secrets(text: str) -> str:
    """Заменить секреты в тексте на ``***``, не портя обычные слова.

    Правила по порядку: DSN с паролем, ``Bearer``/``Basic``-креды, пары
    ``ключ=значение``/``ключ: значение`` для известных имён ключей и, наконец,
    длинные url-safe строки, похожие на утёкший токен. Идемпотентна.
    """
    if not text or not isinstance(text, str):
        return text

    masked = _DSN_RE.sub(_mask_dsn, text)
    masked = _AUTH_SCHEME_RE.sub(_mask_auth_scheme, masked)
    masked = _SECRET_PAIR_RE.sub(_mask_pair, masked)
    return _TOKEN_LIKE_RE.sub(_mask_token_like, masked)


def _sanitize_path(value: str) -> tuple[str, str | None]:
    """Разделить URL на путь и query: query отдельно и под маской."""
    parts = urlsplit(value)
    query = mask_secrets(parts.query) if parts.query else None
    return mask_secrets(parts.path), query


def _sanitize_extra(key: str, value: Any) -> Any:
    """Маскировать строковое extra-поле; не-строки остаются как есть."""
    if key == "path":
        return value  # разбирается отдельно: из пути нужен ещё query
    if isinstance(value, str):
        return mask_secrets(value)
    return value


class JsonFormatter(logging.Formatter):
    """Форматтер одной строки JSON: ts/level/logger/msg/request_id + allowlist."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": mask_secrets(record.getMessage()),
            "request_id": current_request_id(),
        }
        for key in EXTRA_ALLOWLIST:
            if key == "request_id":
                continue
            if hasattr(record, key):
                payload[key] = _sanitize_extra(key, getattr(record, key))
        if isinstance(payload.get("path"), str):
            path_only, query = _sanitize_path(payload["path"])
            payload["path"] = path_only
            if query and "query" not in payload:
                payload["query"] = query
        if record.exc_info:
            payload["exc_info"] = mask_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", *, stream: Any = None, json: bool = True) -> None:
    """Настроить корневой логгер. Идемпотентна: своих обработчиков всегда один."""
    root = logging.getLogger()
    root.setLevel(level.upper() if isinstance(level, str) else level)

    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            root.removeHandler(handler)

    handler = logging.StreamHandler(stream or sys.stderr)
    setattr(handler, _HANDLER_MARKER, True)
    if json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(_TEXT_FORMAT))
    root.addHandler(handler)


def _query_hash(sql: str) -> str:
    """sha1 первых 200 символов SQL — стабильный отпечаток без текста запроса."""
    return hashlib.sha1(sql[:200].encode("utf-8")).hexdigest()


def _row_count(result: Any) -> int | None:
    """Попытаться получить число строк из результата запроса."""
    if result is None:
        return None
    if isinstance(result, int):
        return result
    try:
        return len(result)
    except TypeError:
        return getattr(result, "rowcount", None)


class SlowQueryLogger:
    """Логгер медленных SQL-запросов (``event=slow_query``)."""

    def __init__(
        self, threshold_ms: float = 200.0, *, logger: logging.Logger | None = None
    ) -> None:
        self.threshold_ms = threshold_ms
        self._logger = logger or logging.getLogger("app.observability.slow_query")

    def log(self, sql: str, duration_ms: float, rows: int | None = None) -> None:
        """Записать slow_query, если запрос дольше порога."""
        if duration_ms < self.threshold_ms:
            return
        self._logger.warning(
            "slow query",
            extra={
                "event": "slow_query",
                "duration_ms": round(duration_ms, 3),
                "query_hash": _query_hash(sql),
                "rows": rows,
            },
        )

    async def measure(
        self,
        sql: str,
        query: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Выполнить (sync/async) запрос, замерить время и, если медленно, залогировать."""
        started = time.perf_counter()
        result = query(*args, **kwargs)
        if isinstance(result, Awaitable):
            result = await result
        duration_ms = (time.perf_counter() - started) * 1000
        self.log(sql, duration_ms, _row_count(result))
        return result


__all__ = [
    "EXTRA_ALLOWLIST",
    "MASK",
    "JsonFormatter",
    "SlowQueryLogger",
    "configure_logging",
    "mask_secrets",
]
