"""Declarative table metadata shared by the SQLite and PostgreSQL dialects.

Scope of this module: **metadata only**. A table is described once (names,
scalars, nullability, defaults, enums, PK order, indexes) and rendered by
``app/db/schema/dialects.py``. Nothing here touches a live database, and
nothing here can produce SQL on its own.

Safety rules the rest of the package relies on:

* every table/column name must match :data:`NAME_RE`; unknown identifiers are
  rejected with :class:`SchemaError` instead of being pasted into SQL;
* only tables registered in a :class:`Registry` are addressable by name;
* tables are frozen: a registered entry cannot be mutated afterwards.

Deliberately *not* modelled yet (later cards): identity/autoincrement,
partitioning, ``org_id``-style derived columns.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType

__all__ = [
    "CHAT_FILTERS",
    "IMMUNITIES",
    "REGISTRY",
    "Column",
    "Index",
    "Ref",
    "Registry",
    "Scalar",
    "SchemaError",
    "Table",
    "table",
]

#: Unquoted identifiers we are willing to quote. Lowercase snake_case keeps the
#: manifest identical to the existing DDL (``chat_id``, ``idx_immunities_until``).
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


class SchemaError(ValueError):
    """The manifest is malformed or an unknown table/column was addressed."""


def check_name(kind: str, name: object) -> str:
    """Validate one identifier and return it unchanged."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise SchemaError(f"{kind}: недопустимый идентификатор {name!r}")
    return name


class Scalar(str, Enum):
    """Storage-neutral column type; the dialect maps it to a real SQL type."""

    INT = "int"  # ids, counters, chat_id/user_id (fits in 64 bits)
    INT32 = "int32"  # PostgreSQL INTEGER, например пороги
    EPOCH = "epoch"  # unix seconds, UTC - never a DATETIME
    REAL = "real"  # weights / scores
    TEXT = "text"
    BOOL = "bool"  # SQLite 0/1 + CHECK, PostgreSQL BOOLEAN
    JSON = "json"  # SQLite TEXT, PostgreSQL JSONB


@dataclass(frozen=True, slots=True)
class Column:
    """One column. ``pk`` is the 1-based position in the primary key (0 = none)."""

    name: str
    scalar: Scalar
    nullable: bool = True
    default: int | float | bool | str | None = None
    enum: tuple[str, ...] = ()
    pk: int = 0
    check: str | None = None  # статическое выражение из манифеста, как Index.where

    def __post_init__(self) -> None:
        check_name("column", self.name)
        if not isinstance(self.scalar, Scalar):
            raise SchemaError(f"{self.name}: неизвестный scalar {self.scalar!r}")
        if self.pk and self.nullable:
            raise SchemaError(f"{self.name}: колонка первичного ключа не может быть NULL")
        if self.enum and self.scalar is not Scalar.TEXT:
            raise SchemaError(f"{self.name}: enum допустим только для TEXT")
        for value in self.enum:
            if not isinstance(value, str):
                raise SchemaError(f"{self.name}: значения enum должны быть строками")
        if self.scalar is Scalar.JSON and self.default is None:
            object.__setattr__(self, "default", "{}")

    @property
    def is_json(self) -> bool:
        return self.scalar is Scalar.JSON


@dataclass(frozen=True, slots=True)
class Index:
    """An index over registered columns; ``where`` is a partial-index predicate."""

    name: str
    columns: tuple[str, ...]
    unique: bool = False
    where: str | None = None

    def __post_init__(self) -> None:
        check_name("index", self.name)
        if not self.columns:
            raise SchemaError(f"{self.name}: индекс без колонок")
        for column in self.columns:
            check_name("index column", column)


@dataclass(frozen=True, slots=True)
class Ref:
    """Внешний ключ; родительская таблица может быть вне манифеста."""

    table: str
    columns: tuple[str, ...]
    target: tuple[str, ...]
    on_delete: str = "NO ACTION"

    def __post_init__(self) -> None:
        check_name("referenced table", self.table)
        if not self.columns or len(self.columns) != len(self.target):
            raise SchemaError(f"{self.table}: несовпадающие колонки внешнего ключа")
        for name in (*self.columns, *self.target):
            check_name("foreign key column", name)
        if self.on_delete not in ("NO ACTION", "CASCADE", "RESTRICT", "SET NULL", "SET DEFAULT"):
            raise SchemaError(f"{self.table}: недопустимый ON DELETE {self.on_delete!r}")


@dataclass(frozen=True, slots=True)
class Table:
    """A registered table: validated metadata, no side effects."""

    name: str
    columns: tuple[Column, ...]
    indexes: tuple[Index, ...] = ()
    #: Column carrying the tenant/org scope. ``None`` = unscoped. CRUD refuses
    #: to build generic access for a scoped table (fail-closed, see crud.py).
    scope_column: str | None = None
    refs: tuple[Ref, ...] = ()
    _by_name: Mapping[str, Column] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        check_name("table", self.name)
        if not self.columns:
            raise SchemaError(f"{self.name}: таблица без колонок")
        seen: dict[str, Column] = {}
        positions: list[int] = []
        for column in self.columns:
            if column.name in seen:
                raise SchemaError(f"{self.name}.{column.name}: колонка объявлена дважды")
            seen[column.name] = column
            if column.pk:
                positions.append(column.pk)
        if positions and sorted(positions) != list(range(1, len(positions) + 1)):
            raise SchemaError(f"{self.name}: позиции PRIMARY KEY должны быть 1..N")
        for index in self.indexes:
            for name in index.columns:
                if name not in seen:
                    raise SchemaError(f"{self.name}.{index.name}: неизвестная колонка {name}")
        for ref in self.refs:
            for name in ref.columns:
                if name not in seen:
                    raise SchemaError(f"{self.name}: неизвестная колонка внешнего ключа {name}")
        if self.scope_column is not None and self.scope_column not in seen:
            raise SchemaError(f"{self.name}: scope_column {self.scope_column} не существует")
        object.__setattr__(self, "_by_name", MappingProxyType(seen))

    def column(self, name: str) -> Column:
        """Look up a registered column; anything else is a schema error."""
        try:
            return self._by_name[name]
        except KeyError:
            raise SchemaError(f"{self.name}: неизвестная колонка {name!r}") from None

    @property
    def pk_columns(self) -> tuple[Column, ...]:
        return tuple(sorted((c for c in self.columns if c.pk), key=lambda c: c.pk))

    @property
    def field_columns(self) -> tuple[Column, ...]:
        """Every non-PK column, in manifest order."""
        return tuple(c for c in self.columns if not c.pk)


class Registry:
    """A fixed set of tables addressable by name (no global magic, no SQL)."""

    __slots__ = ("_tables",)

    def __init__(self, *tables: Table) -> None:
        self._tables: dict[str, Table] = {}
        for entry in tables:
            self.register(entry)

    def register(self, entry: Table) -> Table:
        if not isinstance(entry, Table):
            raise SchemaError(f"ожидалась Table, получено {type(entry).__name__}")
        if entry.name in self._tables:
            raise SchemaError(f"{entry.name}: таблица уже зарегистрирована")
        self._tables[entry.name] = entry
        return entry

    def get(self, name: str) -> Table:
        try:
            return self._tables[name]
        except KeyError:
            raise SchemaError(f"неизвестная таблица {name!r}") from None

    def __contains__(self, name: object) -> bool:
        return name in self._tables

    def __iter__(self) -> Iterator[Table]:
        return iter(self._tables.values())

    def __len__(self) -> int:
        return len(self._tables)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._tables)


# ---------------------------------------------------------------- manifest ---
#: Pilot table: 5 columns, composite PK, one index, no FK / no JSON. Mirrors
#: ``migrations/006_immunity.sql`` and ``db/pg/schema.sql`` (``immunities``).
IMMUNITIES = Table(
    name="immunities",
    columns=(
        Column("chat_id", Scalar.INT, nullable=False, pk=1),
        Column("user_id", Scalar.INT, nullable=False, pk=2),
        Column("until", Scalar.EPOCH, nullable=False),
        Column("granted_by", Scalar.INT),
        Column("created_at", Scalar.EPOCH, nullable=False),
    ),
    indexes=(Index("idx_immunities_until", ("until",)),),
)

#: Второй пилот: форма существующих таблиц в SQLite и PostgreSQL.
CHAT_FILTERS = Table(
    name="chat_filters",
    columns=(
        Column("chat_id", Scalar.INT, nullable=False, pk=1),
        Column("detector", Scalar.TEXT, nullable=False, pk=2),
        Column("enabled", Scalar.BOOL, nullable=False, default=True),
        Column("weight", Scalar.REAL, nullable=False, default=1.0, check="weight >= 0"),
        Column("threshold", Scalar.INT32, check="threshold IS NULL OR threshold BETWEEN 0 AND 100"),
        Column("options_json", Scalar.JSON, nullable=False),
    ),
    refs=(Ref("chats", ("chat_id",), ("chat_id",), on_delete="CASCADE"),),
)

#: The only production registry. A new table is added here, next to its DDL.
REGISTRY = Registry(IMMUNITIES, CHAT_FILTERS)


def table(name: str) -> Table:
    """Resolve a registered table by name."""
    return REGISTRY.get(name)
