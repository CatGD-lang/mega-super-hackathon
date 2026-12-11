"""Webhook-транспорт: приём апдейтов, дедупликация и раскладка по шардам."""

from __future__ import annotations

from app.transport.dedup import DedupStore, MemoryDedup, SqlDedup
from app.transport.shards import ShardRouter
from app.transport.webhook import (
    ACCEPTED,
    DEFAULT_DEDUP_TTL,
    DUPLICATE,
    INVALID,
    REJECTED,
    UNAUTHORIZED,
    HandleResult,
    UpdateEnvelope,
    WebhookReceiver,
    parse_update,
    verify_secret,
)

__all__ = [
    "ACCEPTED",
    "DEFAULT_DEDUP_TTL",
    "DUPLICATE",
    "INVALID",
    "REJECTED",
    "UNAUTHORIZED",
    "DedupStore",
    "HandleResult",
    "MemoryDedup",
    "ShardRouter",
    "SqlDedup",
    "UpdateEnvelope",
    "WebhookReceiver",
    "parse_update",
    "verify_secret",
]
