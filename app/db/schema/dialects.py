"""DDL/SQL text emitters for the two supported dialects.

Two concrete dialects, no plugin system: ``SQLITE`` and ``PG``. They differ in
type mapping, placeholder syntax and driver semantics - nothing else. The
emitters are pure functions of the manifest, so PG SQL can be asserted in
unit tests without a running server.

Rules:

* identifiers come from :class:`~app.db.schema.tables.Column`/:class:`Table`
  objects and are always double-quoted; values are always bind parameters;
* ``IF NOT EXISTS`` everywhere - the foundation is additive only;
* ``create_table`` assumes the order of ``Table.columns`` (no FK yet, so no
  dependency sorting).
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from typing import Any

from app.db.schema.tables import Column, Index, Scalar, SchemaError, Table

__all__ = ["PG", "SQLITE", "Dialect", "PgDialect", "SqliteDialect", "quote"]


def quote(identifier: str) -> str:
    """Quote a validated identifier (``"chat_id"``)."""
    return '"' + identifier.replace('"', '""') + '"'


def _bool_literal(value: bool) -> str:
    return "1" if value else "0"


class Dialect(ABC):
    """Type map + SQL text for one database engine."""

    name: str
    #: Whether statements built by this dialect may be executed right now.
    #: PostgreSQL execution arrives with the repositories card; only its SQL
    #: text is part of this one.
    executable: bool

    #: scalar -> SQL type name
    types: dict[Scalar, str]

    @abstractmethod
    def placeholder(self, position: int) -> str:
        """Bind placeholder for 1-based ``position``."""

    def literal(self, value: object) -> str:
        """Render a manifest value as a SQL literal (defaults, enum members)."""
        if isinstance(value, bool):
            return _bool_literal(value)
        if isinstance(value, int):
            return str(value)
        if isinstance(value, str):
            return "'" + value.replace("'", "''") + "'"
        raise SchemaError(f"недопустимый литерал {value!r}")

    def encode(self, column: Column, value: Any) -> Any:
        """Convert a Python value into what the driver expects for ``column``."""
        if value is None:
            return None
        if column.is_json:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        if column.scalar is Scalar.BOOL:
            return int(bool(value))
        return value

    def decode(self, column: Column, value: Any) -> Any:
        """Driver value -> contract value (JSON text -> dict/list)."""
        if value is None or not column.is_json:
            return value
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        if isinstance(value, str):
            return json.loads(value)
        return value  # уже dict/list (asyncpg)

    def column_type(self, column: Column) -> str:
        try:
            return self.types[column.scalar]
        except KeyError:
            raise SchemaError(f"{column.name}: нет типа для {column.scalar}") from None

    def column_default(self, column: Column) -> str:
        if column.default is None:
            return ""
        return " DEFAULT " + self.literal(column.default)

    def column_checks(self, column: Column) -> list[str]:
        """Dialect-specific ``CHECK`` clauses for one column."""
        checks: list[str] = []
        if column.enum:
            allowed = ", ".join(self.literal(value) for value in column.enum)
            checks.append(f"{quote(column.name)} IN ({allowed})")
        return checks

    def column_sql(self, column: Column) -> str:
        parts = [quote(column.name), self.column_type(column)]
        if not column.nullable:
            parts.append("NOT NULL")
        default = self.column_default(column)
        if default:
            parts.append(default.strip())
        parts.extend(f"CHECK ({check})" for check in self.column_checks(column))
        return " ".join(parts)

    def create_table(self, table: Table) -> str:
        lines = [self.column_sql(column) for column in table.columns]
        pk = table.pk_columns
        if pk:
            names = ", ".join(quote(column.name) for column in pk)
            lines.append(f"PRIMARY KEY ({names})")
        body = ",\n    ".join(lines)
        return f"CREATE TABLE IF NOT EXISTS {quote(table.name)} (\n    {body}\n);"

    def index_predicate(self, index: Index) -> str | None:
        """Partial-index predicate for this dialect (``None`` = full index)."""
        return index.where

    def create_index(self, table: Table, index: Index) -> str:
        method = index.method.upper() if index.method else None
        if method not in {None, "BRIN"}:
            raise SchemaError(f"{index.name}: метод {method} не поддержан в этом каркасе")
        unique = "UNIQUE " if index.unique else ""
        using = f" USING {method}" if method else ""
        columns = ", ".join(quote(name) for name in index.columns)
        sql = (
            f"CREATE {unique}INDEX IF NOT EXISTS {quote(index.name)}"
            f" ON {quote(table.name)}{using} ({columns})"
        )
        predicate = self.index_predicate(index)
        if predicate:
            sql += f" WHERE {predicate}"
        return sql + ";"

    def ddl(self, table: Table) -> list[str]:
        """All statements needed to create ``table`` on this engine."""
        return [self.create_table(table)] + [
            self.create_index(table, index) for index in table.indexes
        ]

    def select_expr(self, column: Column) -> str:
        """Column expression that keeps the SQLite row convention."""
        return quote(column.name)


class SqliteDialect(Dialect):
    name = "sqlite"
    executable = True
    types = {
        Scalar.INT: "INTEGER",
        Scalar.EPOCH: "INTEGER",
        Scalar.REAL: "REAL",
        Scalar.TEXT: "TEXT",
        Scalar.BOOL: "INTEGER",
        Scalar.JSON: "TEXT",
    }

    def placeholder(self, position: int) -> str:
        return "?"

    def column_checks(self, column: Column) -> list[str]:
        checks = super().column_checks(column)
        if column.scalar is Scalar.BOOL:
            checks.append(f"{quote(column.name)} IN (0, 1)")
        return checks


class PgDialect(Dialect):
    name = "pg"
    executable = False
    types = {
        Scalar.INT: "BIGINT",
        Scalar.EPOCH: "BIGINT",
        Scalar.REAL: "DOUBLE PRECISION",
        Scalar.TEXT: "TEXT",
        Scalar.BOOL: "BOOLEAN",
        Scalar.JSON: "JSONB",
    }

    def placeholder(self, position: int) -> str:
        return f"${position}"

    def encode(self, column: Column, value: Any) -> Any:
        if value is None:
            return None
        if column.scalar is Scalar.BOOL:
            return bool(value)
        return value  # asyncpg knows JSONB natively

    def literal(self, value: object) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str) and value == "{}":
            return "'{}'"
        return super().literal(value)

    def column_default(self, column: Column) -> str:
        default = super().column_default(column)
        if default and column.is_json:
            default += "::jsonb"
        return default

    def index_predicate(self, index: Index) -> str | None:
        return index.pg_where if index.pg_where is not None else index.where

    def select_expr(self, column: Column) -> str:
        expr = quote(column.sql_name)
        if column.is_json:
            expr += f"::text AS {quote(column.name)}"
        elif column.sql_name != column.name:
            expr += f" AS {quote(column.name)}"
        return expr


SQLITE = SqliteDialect()
PG = PgDialect()

DIALECTS: dict[str, Dialect] = {SQLITE.name: SQLITE, PG.name: PG}


def dialect_for(name: str) -> Dialect:
    try:
        return DIALECTS[name]
    except KeyError:
        raise SchemaError(f"неизвестный диалект {name!r}") from None
