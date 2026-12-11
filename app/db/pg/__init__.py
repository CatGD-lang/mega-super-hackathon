"""PostgreSQL-бэкенд: пул, миграции, партиции.

Публичный минимум для остального кода (``app/db/factory.py``,
``app/db/pg/store.py`` и тестов): :func:`open_pool`, :func:`migrate`,
:func:`ensure_partitions`, :func:`apply_schema`. Всё остальное живёт в
подмодулях и импортируется напрямую.
"""

from __future__ import annotations

from app.db.pg.migrate import apply_schema, ensure_partitions, migrate
from app.db.pg.pool import open_pool

__all__ = ["apply_schema", "ensure_partitions", "migrate", "open_pool"]
