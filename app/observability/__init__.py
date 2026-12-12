"""Наблюдаемость: request-id в контексте, JSON-логи, метрики Prometheus, /api/ready.

Точка входа для приложения:

    from app.observability import configure_logging, install, metrics_router, ready_router

Порядок middleware: request-id (A9) -> metrics (A13) -> gzip/etag.
"""

from app.observability.context import (
    RequestIdMiddleware,
    bind_request_id,
    current_request_id,
    new_request_id,
    request_id_var,
    reset_request_id,
    set_request_id,
)
from app.observability.logging import (
    EXTRA_ALLOWLIST,
    JsonFormatter,
    SlowQueryLogger,
    configure_logging,
)
from app.observability.metrics import (
    REGISTRY,
    install,
    metrics_router,
    record_http_request,
    render_metrics,
)
from app.observability.ready import build_ready, ready_router

__all__ = [
    "EXTRA_ALLOWLIST",
    "REGISTRY",
    "JsonFormatter",
    "RequestIdMiddleware",
    "SlowQueryLogger",
    "bind_request_id",
    "build_ready",
    "configure_logging",
    "current_request_id",
    "install",
    "metrics_router",
    "new_request_id",
    "ready_router",
    "record_http_request",
    "render_metrics",
    "request_id_var",
    "reset_request_id",
    "set_request_id",
]
