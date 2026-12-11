"""JSON-логи с request-id и логгер медленных запросов.

``JsonFormatter`` пишет одну строку JSON на запись; ``configure_logging``
идемпотентна (повторный вызов не плодит обработчиков). ``SlowQueryLogger``
пишет ``event=slow_query`` для запросов дольше порога.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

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

_TEXT_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
_HANDLER_MARKER = "_shield_observability"


class JsonFormatter(logging.Formatter):
    """Форматтер одной строки JSON: ts/level/logger/msg/request_id + allowlist."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": current_request_id(),
        }
        for key in EXTRA_ALLOWLIST:
            if key == "request_id":
                continue
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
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
    "JsonFormatter",
    "SlowQueryLogger",
    "configure_logging",
]
