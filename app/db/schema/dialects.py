"""DDL/SQL text emitters for the two supported dialects.

Two concrete dialects, no plugin system: ``SQLITE`` and ``PG``. They differ in
type mapping, placeholder syntax and driver semantics - nothing else. The
emitters are pure functions of the manifest, so PG SQL can be asserted in
unit tests without a running server.

Rules:

* identifiers come from :class:`~app.db.schema.tables.Column`/:class:`Table`
  objects and are always double-quoted; values are always bind parameters;
* ``IF NOT EXISTS`` everywhere - the foundation is additive only;
* ``create_table`` preserves column order; callers create FK parents first.
"""

from __future__ import annotations

import json
import math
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

    def insert_placeholder(self, column: Column, position: int) -> str:
        return self.placeholder(position)

    def select_column(self, column: Column) -> str:
        """Проекция в строковом формате существующих DTO."""
        return quote(column.name)

    def literal(self, value: object) -> str:
        """Render a manifest value as a SQL literal (defaults, enum members)."""
        if isinstance(value, bool):
            return _bool_literal(value)
        if isinstance(value, int):
            return str(value)
        if isinstance(value, float) and math.isfinite(value):
            return repr(value)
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
        if column.check is not None:
            checks.append(column.check)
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
        for ref in table.refs:
            columns = ", ".join(map(quote, ref.columns))
            target = ", ".join(map(quote, ref.target))
            lines.append(
                f"FOREIGN KEY ({columns}) REFERENCES {quote(ref.table)} ({target})"
                f" ON DELETE {ref.on_delete}"
            )
        body = ",\n    ".join(lines)
        return f"CREATE TABLE IF NOT EXISTS {quote(table.name)} (\n    {body}\n);"

    def create_index(self, table: Table, index: Index) -> str:
        unique = "UNIQUE " if index.unique else ""
        columns = ", ".join(quote(name) for name in index.columns)
        sql = (
            f"CREATE {unique}INDEX IF NOT EXISTS {quote(index.name)}"
            f" ON {quote(table.name)} ({columns})"
        )
        if index.where:
            sql += f" WHERE {index.where}"
        return sql + ";"

    def ddl(self, table: Table) -> list[str]:
        """All statements needed to create ``table`` on this engine."""
        return [self.create_table(table)] + [
            self.create_index(table, index) for index in table.indexes
        ]


class SqliteDialect(Dialect):
    name = "sqlite"
    executable = True
    types = {
        Scalar.INT: "INTEGER",
        Scalar.INT32: "INTEGER",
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
        Scalar.INT32: "INTEGER",
        Scalar.EPOCH: "BIGINT",
        Scalar.REAL: "DOUBLE PRECISION",
        Scalar.TEXT: "TEXT",
        Scalar.BOOL: "BOOLEAN",
        Scalar.JSON: "JSONB",
    }

    def placeholder(self, position: int) -> str:
        return f"${position}"

    def insert_placeholder(self, column: Column, position: int) -> str:
        placeholder = self.placeholder(position)
        return f"{placeholder}::jsonb" if column.is_json else placeholder

    def select_column(self, column: Column) -> str:
        name = super().select_column(column)
        return f"{name}::text AS {name}" if column.is_json else name

    def encode(self, column: Column, value: Any) -> Any:
        if value is not None and column.scalar is Scalar.BOOL:
            return bool(value)
        # Стандартный кодек asyncpg принимает JSONB как JSON-текст, не dict.
        return super().encode(column, value)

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


SQLITE = SqliteDialect()
PG = PgDialect()

DIALECTS: dict[str, Dialect] = {SQLITE.name: SQLITE, PG.name: PG}


def dialect_for(name: str) -> Dialect:
    try:
        return DIALECTS[name]
    except KeyError:
        raise SchemaError(f"неизвестный диалект {name!r}") from None
