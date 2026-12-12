"""Schema foundation: one table description, two dialects, four CRUD primitives.

Public surface is deliberately small::

    from app.db.schema import IMMUNITIES, IMMUNITIES_CRUD, PG, Crud

Out of scope for this package (later cards): versioned manifest application,
drift reports, identity/partitioned tables.
"""

from __future__ import annotations

from app.db.schema.crud import CHAT_FILTERS_CRUD, IMMUNITIES_CRUD, Crud, CrudSpec, Statement
from app.db.schema.dialects import PG, SQLITE, Dialect, PgDialect, SqliteDialect, quote
from app.db.schema.tables import (
    CHAT_FILTERS,
    IMMUNITIES,
    REGISTRY,
    Column,
    Index,
    Ref,
    Registry,
    Scalar,
    SchemaError,
    Table,
    table,
)

__all__ = [
    "CHAT_FILTERS",
    "CHAT_FILTERS_CRUD",
    "IMMUNITIES",
    "IMMUNITIES_CRUD",
    "PG",
    "REGISTRY",
    "SQLITE",
    "Column",
    "Crud",
    "CrudSpec",
    "Dialect",
    "Index",
    "PgDialect",
    "Ref",
    "Registry",
    "Scalar",
    "SchemaError",
    "SqliteDialect",
    "Statement",
    "Table",
    "quote",
    "table",
]
