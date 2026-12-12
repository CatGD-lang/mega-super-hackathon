"""Four narrow CRUD primitives: get / upsert / delete / purge.

Nothing generic: no free-form ``where`` strings, no dynamic column names, no
``list`` helper. Identifiers come from the registered :class:`Table` only,
values are always bind parameters, and a composite primary key must be passed
whole.

Fail-closed tenancy: a table declaring ``scope_column`` (e.g. ``org_id``) gets
**no** CRUD at all here - a generic upsert could write into another tenant's
row, and the correct scoped API needs the portal card's rules. Constructing
:class:`Crud` for such a table raises :class:`SchemaError`.

PostgreSQL text is fully built by this module (asserted in unit tests) but
execution is gated by ``Dialect.executable``: wiring PG stores is a later card.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.db.schema.dialects import SQLITE, Dialect, quote
from app.db.schema.tables import CHAT_FILTERS, IMMUNITIES, Column, Scalar, SchemaError, Table

__all__ = ["CHAT_FILTERS_CRUD", "IMMUNITIES_CRUD", "Crud", "CrudSpec", "Statement"]

_CONFLICT_MODES = frozenset({"update", "nothing"})


@dataclass(frozen=True, slots=True)
class Statement:
    """SQL text plus the bind values, in placeholder order."""

    sql: str
    params: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True)
class CrudSpec:
    """Which table columns a feature writes, and how conflicts resolve."""

    table: Table
    fields: tuple[str, ...]
    now_fields: tuple[str, ...] = ()
    json_fields: tuple[str, ...] = ()
    on_conflict: str = "update"

    def __post_init__(self) -> None:
        if not isinstance(self.table, Table):
            raise SchemaError("CrudSpec.table должен быть Table")
        if not self.table.pk_columns:
            raise SchemaError(f"{self.table.name}: CRUD требует первичный ключ")
        if self.on_conflict not in _CONFLICT_MODES:
            raise SchemaError(f"on_conflict: ожидалось {sorted(_CONFLICT_MODES)}")
        known = {column.name for column in self.table.field_columns}
        if not self.fields:
            raise SchemaError(f"{self.table.name}: пустой список записываемых колонок")
        for name in self.fields:
            if name not in known:
                raise SchemaError(f"{self.table.name}: {name!r} не записываемая колонка")
        if len(set(self.fields)) != len(self.fields):
            raise SchemaError(f"{self.table.name}: fields содержит дубликаты")
        for group, values in (("now_fields", self.now_fields), ("json_fields", self.json_fields)):
            for name in values:
                if name not in self.fields:
                    raise SchemaError(f"{self.table.name}: {group} -> {name!r} вне fields")
                if group == "json_fields" and self.table.column(name).scalar is not Scalar.JSON:
                    raise SchemaError(f"{self.table.name}.{name}: не JSON-колонка")


class Crud:
    """Statements + (SQLite-only, for now) execution for one :class:`CrudSpec`."""

    __slots__ = ("_dialect", "_spec", "_table")

    def __init__(self, spec: CrudSpec, *, dialect: Dialect = SQLITE) -> None:
        table = spec.table
        if table.scope_column is not None:
            raise SchemaError(
                f"{table.name}: таблица с tenant scope ({table.scope_column}) "
                "не получает универсальный CRUD - нужен явный scoped-API"
            )
        self._spec = spec
        self._table = table
        self._dialect = dialect

    # ------------------------------------------------------------- keys ---
    @property
    def table(self) -> Table:
        return self._table

    @property
    def dialect(self) -> Dialect:
        return self._dialect

    def _key_params(self, key: Mapping[str, Any]) -> list[tuple[Column, Any]]:
        """Validate that ``key`` is exactly the full primary key."""
        pk = self._table.pk_columns
        expected = tuple(column.name for column in pk)
        if set(key) != set(expected):
            raise SchemaError(
                f"{self._table.name}: ключ должен быть полным {expected}, получено "
                f"{tuple(sorted(key))}"
            )
        return [(column, key[column.name]) for column in pk]

    def _where(self, pairs: Sequence[tuple[Column, Any]]) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for offset, (column, value) in enumerate(pairs):
            placeholder = self._dialect.placeholder(offset + 1)
            clauses.append(f"{quote(column.name)} = {placeholder}")
            params.append(self._dialect.encode(column, value))
        return " AND ".join(clauses), params

    def _row_params(
        self, values: Mapping[str, Any], now: int | None
    ) -> tuple[list[Column], list[Any]]:
        """Validate an upsert payload and lay it out in INSERT order."""
        pk = self._table.pk_columns
        known = {column.name for column in pk} | set(self._spec.fields)
        unknown = set(values) - known
        if unknown:
            raise SchemaError(f"{self._table.name}: неизвестные колонки {tuple(sorted(unknown))}")
        missing = [column.name for column in pk if column.name not in values]
        if missing:
            raise SchemaError(f"{self._table.name}: в ключе не хватает {missing}")
        now_value = (
            (int(time.time()) if now is None else int(now)) if self._spec.now_fields else None
        )
        columns = list(pk)
        params = [self._dialect.encode(column, values[column.name]) for column in pk]
        for name in self._spec.fields:
            column = self._table.column(name)
            if name in self._spec.now_fields:
                if name in values:
                    raise SchemaError(
                        f"{self._table.name}.{name}: инжектируется через now, не из values"
                    )
                raw: Any = now_value
            elif name in values:
                raw = values[name]
            elif column.nullable:
                raw = None
            elif column.default is not None:
                # Колонка с DEFAULT: не передана -> её не трогаем вообще, чтобы
                # INSERT взял значение из схемы, а ON CONFLICT не затирал чужое.
                continue
            else:
                raise SchemaError(f"{self._table.name}.{name}: обязательная колонка не передана")
            columns.append(column)
            params.append(self._dialect.encode(column, raw))
        return columns, params

    # -------------------------------------------------------- statements ---
    @property
    def select_columns(self) -> str:
        return ", ".join(self._dialect.select_column(column) for column in self._table.columns)

    def get_sql(self, key: Mapping[str, Any]) -> Statement:
        where, params = self._where(self._key_params(key))
        sql = f"SELECT {self.select_columns} FROM {quote(self._table.name)} WHERE {where}"
        return Statement(sql, tuple(params))

    def upsert_sql(self, values: Mapping[str, Any], *, now: int | None = None) -> Statement:
        """Insert-or-update one full row.

        Called with a subset of fields: nullable columns are written as NULL
        (explicit overwrite, like the SQLite/``pg`` repositories do), columns
        with a manifest ``DEFAULT`` are left out entirely, and a non-nullable
        column without default is a caller bug (:class:`SchemaError`).
        """
        columns, params = self._row_params(values, now)
        pk = self._table.pk_columns
        target = ", ".join(quote(column.name) for column in pk)
        names = ", ".join(quote(column.name) for column in columns)
        values_sql = ", ".join(
            self._dialect.insert_placeholder(column, position)
            for position, column in enumerate(columns, start=1)
        )
        sql = f"INSERT INTO {quote(self._table.name)} ({names}) VALUES ({values_sql})"
        updates = [column for column in columns if not column.pk]
        if self._spec.on_conflict == "update" and updates:
            assignments = ", ".join(
                f"{quote(column.name)} = excluded.{quote(column.name)}" for column in updates
            )
            sql += f" ON CONFLICT ({target}) DO UPDATE SET {assignments}"
        else:
            sql += f" ON CONFLICT ({target}) DO NOTHING"
        return Statement(sql, tuple(params))

    def delete_sql(self, key: Mapping[str, Any]) -> Statement:
        where, params = self._where(self._key_params(key))
        sql = f"DELETE FROM {quote(self._table.name)} WHERE {where}"
        return Statement(sql, tuple(params))

    def purge_sql(self, column: str, *, cutoff: int) -> Statement:
        """Delete rows whose epoch ``column`` is ``<= cutoff`` (maintenance)."""
        target = self._table.column(column)
        if target.scalar is not Scalar.EPOCH:
            raise SchemaError(f"{self._table.name}.{column}: purge допустим только для EPOCH")
        placeholder = self._dialect.placeholder(1)
        sql = f"DELETE FROM {quote(self._table.name)} WHERE {quote(column)} <= {placeholder}"
        return Statement(sql, (int(cutoff),))

    # --------------------------------------------------------- execution ---
    def _require_execution(self) -> None:
        if not self._dialect.executable:
            raise SchemaError(
                f"{self._dialect.name}: выполнение не подключено (только SQL), "
                "см. Dialect.executable"
            )

    async def get(self, conn: Any, key: Mapping[str, Any]) -> dict[str, Any] | None:
        self._require_execution()
        statement = self.get_sql(key)
        cursor = await conn.execute(statement.sql, statement.params)
        try:
            row = await cursor.fetchone()
            if row is None:
                return None
            raw = _row_dict(cursor, row)
            for column in self._table.columns:
                if column.name in raw:
                    raw[column.name] = self._dialect.decode(column, raw[column.name])
            return raw
        finally:
            await cursor.close()

    async def upsert(self, conn: Any, values: Mapping[str, Any], *, now: int | None = None) -> None:
        self._require_execution()
        statement = self.upsert_sql(values, now=now)
        cursor = await conn.execute(statement.sql, statement.params)
        await cursor.close()

    async def delete(self, conn: Any, key: Mapping[str, Any]) -> bool:
        self._require_execution()
        statement = self.delete_sql(key)
        cursor = await conn.execute(statement.sql, statement.params)
        try:
            return (cursor.rowcount or 0) > 0
        finally:
            await cursor.close()

    async def purge(self, conn: Any, column: str, *, cutoff: int) -> int:
        self._require_execution()
        statement = self.purge_sql(column, cutoff=cutoff)
        cursor = await conn.execute(statement.sql, statement.params)
        try:
            return max(cursor.rowcount or 0, 0)
        finally:
            await cursor.close()


def _row_dict(cursor: Any, row: Any) -> dict[str, Any]:
    """Driver row -> plain dict keyed by SQLite column names."""
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    names = [description[0] for description in cursor.description or ()]
    return dict(zip(names, row, strict=False))


#: Pilot: immunity upsert (``grant``) and expiry cleanup (``purge_expired``).
IMMUNITIES_CRUD = CrudSpec(
    table=IMMUNITIES,
    fields=("until", "granted_by", "created_at"),
    now_fields=("created_at",),
)

CHAT_FILTERS_CRUD = CrudSpec(
    table=CHAT_FILTERS,
    fields=tuple(column.name for column in CHAT_FILTERS.field_columns),
    json_fields=("options_json",),
)
