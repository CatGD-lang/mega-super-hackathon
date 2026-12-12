"""Реестр версий и PG-runner явных упорядоченных миграций.

Модуль ничего не генерирует и не сравнивает схемы: он применяет **приложенные**
SQL-миграции (``Migration``) по одной, в объявленном порядке, и ведёт учёт в уже
существующей таблице ``schema_migrations`` (``version``/``applied_at``/
``checksum``), которую создаёт baseline ``db/pg/schema.sql``. Легаси-строка
``version = 'schema'`` (одна на весь ``schema.sql``) считается допустимой и в
историю версий не входит.

Свойства runner-а:

* каждая миграция идёт **в своей транзакции** вместе с записью версии — ошибка
  откатывает и DDL, и учёт (уже применённые ранее миграции остаются);
* параллельные мигрирующие процессы сериализуются advisory-локом **на текущую
  схему** (``current_schema()``): разные схемы одной БД друг друга не ждут;
* план пересчитывается **после** взятия лока, поэтому второй процесс видит уже
  применённое и ничего не дублирует;
* неожиданная история — неизвестная версия в учёте, изменённый checksum,
  пропуск в середине (применено ``002`` без ``001``) — это отказ до любых
  записей (``HistoryError``); параметры и реестр проверяются (``ValidationError``).

Использование (хук интеграции, live-вызовов модуль сам не делает)::

    from app.db.schema.versions import apply_registry, load_migrations

    registry = load_migrations(MIGRATIONS_DIR)   # *.sql, версия = stem файла
    applied = await apply_registry(conn, registry)   # conn — одно соединение

SQLite не затрагивается: там остаётся ``app/db/database.py:init_db``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import zlib
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: Таблица учёта версий (её же создаёт ``db/pg/schema.sql``).
LEDGER_TABLE = "schema_migrations"
#: Легаси-версия одной строкой на весь ``db/pg/schema.sql`` — не наша история.
LEGACY_SCHEMA_VERSION = "schema"
#: Пространство ключа advisory-лока: ``0x53594E43`` = b"SYNC" в int32.
LOCK_CLASSID = 0x53594E43
#: Максимальная длина версии (TEXT PK в PG это позволяет, но мусор не нужен).
MAX_VERSION_LENGTH = 64
#: Версия: минимум три цифры, «_», затем snake_case из ``a-z0-9``.
_VERSION_RE = re.compile(r"^(?P<num>\d{3,})_[a-z0-9]+(?:_[a-z0-9]+)*$")
#: Управление транзакцией из миграции запрещено: обёртку делает runner.
_TX_CONTROL_RE = re.compile(
    r"(?im)^\s*(?:begin|commit|rollback|savepoint|release|end|start\s+transaction)\b"
)
#: Не транзакционные операторы PG: в обёртке runner-а они упадут непонятно.
_UNTX_RE = re.compile(r"(?i)\b(?:concurrently|vacuum)\b")

_CREATE_LEDGER_SQL = f"""
CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} (
    version    TEXT        PRIMARY KEY,
    applied_at BIGINT      NOT NULL,
    checksum   TEXT        NOT NULL DEFAULT ''
)
"""
_INSERT_LEDGER_SQL = f"""
INSERT INTO {LEDGER_TABLE} (version, applied_at, checksum)
VALUES ($1, $2, $3)
"""
_SELECT_LEDGER_SQL = f"SELECT version, applied_at, checksum FROM {LEDGER_TABLE}"
_LEDGER_COLUMNS_SQL = """
SELECT column_name
FROM information_schema.columns
WHERE table_schema = current_schema() AND table_name = $1
"""
_LEDGER_EXISTS_SQL = """
SELECT 1
FROM information_schema.tables
WHERE table_schema = current_schema() AND table_name = $1
"""


class ValidationError(ValueError):
    """Некорректный вход runner-а: миграция, реестр, параметр или соединение."""


class HistoryError(ValueError):
    """Учёт ``schema_migrations`` несовместим с объявленным реестром."""


class LedgerError(ValueError):
    """Таблица учёта отсутствует или не имеет нужных колонок."""


def checksum_sql(sql: str) -> str:
    """sha256 SQL в UTF-8 (hex) — то же, что пишется в ``checksum``."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def version_number(version: str) -> int:
    """Числовой префикс версии (``010_x`` → 10) после проверки формата."""
    match = _VERSION_RE.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise ValidationError(
            f"версия {version!r}: нужен формат NNN_snake_case (например, 010_immunity_probe)"
        )
    return int(match.group("num"))


@dataclass(frozen=True, slots=True)
class Migration:
    """Одна явная миграция: версия, SQL и необязательная заметка.

    SQL исполняется целиком (``conn.execute``), поэтому внутри может быть
    несколько выражений. Управление транзакцией и не транзакционные операторы
    (``CONCURRENTLY``, ``VACUUM``) отклоняются на входе: runner сам оборачивает
    миграцию в транзакцию.
    """

    version: str
    sql: str
    note: str = ""

    def __post_init__(self) -> None:
        version_number(self.version)
        if len(self.version) > MAX_VERSION_LENGTH:
            raise ValidationError(f"версия {self.version!r} длиннее {MAX_VERSION_LENGTH} символов")
        if not isinstance(self.sql, str) or not self.sql.strip():
            raise ValidationError(f"миграция {self.version}: пустой SQL")
        if "\x00" in self.sql:
            raise ValidationError(f"миграция {self.version}: NUL-байт в SQL")
        if _TX_CONTROL_RE.search(self.sql):
            raise ValidationError(
                f"миграция {self.version}: BEGIN/COMMIT/ROLLBACK запрещены —"
                " транзакцию открывает runner"
            )
        if _UNTX_RE.search(self.sql):
            raise ValidationError(
                f"миграция {self.version}: CONCURRENTLY/VACUUM не работают в транзакции"
            )
        if not isinstance(self.note, str):
            raise ValidationError(f"миграция {self.version}: note должен быть строкой")

    @property
    def checksum(self) -> str:
        """sha256 SQL этой миграции."""
        return checksum_sql(self.sql)


@dataclass(frozen=True, slots=True)
class MigrationRegistry:
    """Упорядоченный реестр: версии уникальны и строго возрастают.

    Порядок объявлен автором и не пересортировывается: перестановка местами
    (``002`` перед ``001``) — ошибка, а не повод тихо отсортировать.
    """

    migrations: tuple[Migration, ...]

    def __post_init__(self) -> None:
        items = tuple(self.migrations)
        for item in items:
            if not isinstance(item, Migration):
                raise ValidationError(f"в реестре не Migration: {item!r}")
        object.__setattr__(self, "migrations", items)
        previous: int | None = None
        seen: set[str] = set()
        for item in items:
            if item.version in seen:
                raise ValidationError(f"версия {item.version!r} повторяется в реестре")
            seen.add(item.version)
            number = version_number(item.version)
            if previous is not None and number <= previous:
                raise ValidationError(
                    f"версии должны строго возрастать: {item.version!r} идёт после"
                    " версии с большим или равным номером"
                )
            previous = number

    @property
    def versions(self) -> tuple[str, ...]:
        """Версии в объявленном порядке."""
        return tuple(item.version for item in self.migrations)

    def __len__(self) -> int:
        return len(self.migrations)

    def __bool__(self) -> bool:
        return bool(self.migrations)


@dataclass(frozen=True, slots=True)
class LedgerRow:
    """Строка ``schema_migrations`` (как её вернул драйвер)."""

    version: str
    applied_at: int
    checksum: str

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version:
            raise ValidationError(f"строка учёта с пустой версией: {self.version!r}")
        if not isinstance(self.applied_at, int) or self.applied_at < 0:
            raise ValidationError(
                f"строка {self.version!r}: applied_at должен быть неотрицательным int"
            )
        if not isinstance(self.checksum, str):
            raise ValidationError(f"строка {self.version!r}: checksum должен быть строкой")

    @classmethod
    def from_row(cls, row: Any) -> LedgerRow:
        """Собрать строку из записи драйвера (mapping с тремя колонками)."""
        try:
            version = row["version"]
            applied_at = row["applied_at"]
            checksum = row["checksum"]
        except (KeyError, TypeError) as exc:
            raise ValidationError(
                f"в строке учёта нет version/applied_at/checksum: {row!r}"
            ) from exc
        return cls(version=version, applied_at=int(applied_at), checksum=checksum)


@dataclass(frozen=True, slots=True)
class MigrationPlan:
    """Что уже применено и что предстоит: ``pending`` — хвост реестра."""

    applied: tuple[LedgerRow, ...]
    pending: tuple[Migration, ...]

    @property
    def needs_apply(self) -> bool:
        """Есть ли что применять."""
        return bool(self.pending)

    @property
    def applied_versions(self) -> tuple[str, ...]:
        """Версии, уже записанные в учёт (кроме легаси)."""
        return tuple(row.version for row in self.applied)

    @property
    def pending_versions(self) -> tuple[str, ...]:
        """Версии к применению."""
        return tuple(item.version for item in self.pending)


def plan(
    registry: MigrationRegistry,
    rows: Iterable[LedgerRow],
    *,
    legacy_versions: Collection[str] = (LEGACY_SCHEMA_VERSION,),
) -> MigrationPlan:
    """Сверить учёт с реестром и вернуть план применения (чистая функция).

    Отказывает (``HistoryError``), если:

    * в учёте есть версия вне реестра (кроме ``legacy_versions``);
    * версия записана дважды;
    * checksum применённой версии пуст или не совпадает с реестром;
    * применённые версии не образуют префикс реестра (пропуск/перестановка).

    ``ValidationError`` — если реестр или строки учёта не того типа.
    """
    if not isinstance(registry, MigrationRegistry):
        raise ValidationError("plan: ожидается MigrationRegistry")
    legacy = set(legacy_versions)
    for item in legacy:
        if not isinstance(item, str) or not item:
            raise ValidationError(f"legacy_versions: неверная версия {item!r}")
    order = {item.version: item for item in registry.migrations}
    conflict = legacy & set(order)
    if conflict:
        raise ValidationError(f"legacy_versions пересекаются с реестром: {sorted(conflict)}")

    applied_rows: list[LedgerRow] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, LedgerRow):
            raise ValidationError(f"plan: строка учёта не LedgerRow: {row!r}")
        if row.version in legacy:
            continue
        if row.version not in order:
            raise HistoryError(
                f"в учёте версия {row.version!r}, которой нет в реестре —"
                " неожиданная история (легаси-строка 'schema' допустима)"
            )
        if row.version in seen:
            raise HistoryError(f"версия {row.version!r} записана в учёт дважды")
        seen.add(row.version)
        expected = order[row.version].checksum
        if not row.checksum:
            raise HistoryError(
                f"версия {row.version!r} применена без checksum — историю нельзя проверить"
            )
        if row.checksum != expected:
            raise HistoryError(
                f"версия {row.version!r} изменена: checksum в учёте {row.checksum[:12]}…,"
                f" в реестре {expected[:12]}…"
            )
        applied_rows.append(row)

    applied_rows.sort(key=lambda row: version_number(row.version))
    applied_set = {row.version for row in applied_rows}
    expected_prefix = {item.version for item in registry.migrations[: len(applied_set)]}
    if applied_set != expected_prefix:
        missing = next(
            item.version for item in registry.migrations if item.version not in applied_set
        )
        extra = sorted(applied_set - expected_prefix, key=version_number)
        raise HistoryError(
            f"история не является префиксом реестра: пропущена {missing!r} до"
            f" уже применённых {extra} — переупорядоченная/неполная история"
        )

    pending = tuple(item for item in registry.migrations if item.version not in applied_set)
    return MigrationPlan(applied=tuple(applied_rows), pending=pending)


def lock_key(schema: str) -> tuple[int, int]:
    """Ключ advisory-лока для схемы: ``(класс, crc32(schema))``.

    Одинаков для всех процессов (crc32 — детерминированный), различен для
    разных схем, поэтому миграции в ``public`` и в схеме-пробе не мешают друг
    другу. Коллизия crc32 лишь сериализует лишние случаи, но не ломает учёт.
    """
    if not isinstance(schema, str) or not schema.strip():
        raise ValidationError(f"lock_key: пустое имя схемы {schema!r}")
    raw = zlib.crc32(schema.encode("utf-8"))
    objid = raw if raw < 2**31 else raw - 2**32
    return LOCK_CLASSID, objid


def load_migrations(
    directory: str | Path,
    *,
    pattern: str = "*.sql",
) -> MigrationRegistry:
    """Прочитать ``*.sql`` из каталога в объявленном (числовом) порядке.

    Версия — stem файла (как в SQLite ``init_db``). Дубликаты и имена не по
    формату — ``ValidationError``. Пустой каталог — пустой реестр (хук
    становится no-op, пока миграций нет).
    """
    path = Path(directory)
    if not path.exists():
        raise ValidationError(f"каталог миграций не найден: {path}")
    if not path.is_dir():
        raise ValidationError(f"не каталог: {path}")
    files = sorted(path.glob(pattern), key=lambda item: version_number(item.stem))
    return MigrationRegistry(
        tuple(
            Migration(version=item.stem, sql=item.read_text(encoding="utf-8-sig")) for item in files
        )
    )


async def _ledger_exists(conn: Any) -> bool:
    """Есть ли таблица учёта в текущей схеме (read-only)."""
    return await conn.fetchval(_LEDGER_EXISTS_SQL, LEDGER_TABLE) is not None


async def ensure_ledger(conn: Any) -> bool:
    """Создать таблицу учёта, если её нет; вернуть ``True`` при создании.

    DDL совпадает с ``db/pg/schema.sql`` (``checksum`` обязателен). Существующая
    таблица без ``checksum`` — ``LedgerError``: тихо терять проверку истории
    нельзя, лечится пересозданием baseline-схемы.
    """
    _require_conn(conn, "ensure_ledger")
    existed = await _ledger_exists(conn)
    if not existed:
        async with conn.transaction():
            await conn.execute(_CREATE_LEDGER_SQL)
    columns = await conn.fetch(_LEDGER_COLUMNS_SQL, LEDGER_TABLE)
    names = {row["column_name"] for row in columns}
    missing = {"version", "applied_at", "checksum"} - names
    if missing:
        raise LedgerError(
            f"{LEDGER_TABLE}: нет колонок {sorted(missing)} — накатите baseline"
            " db/pg/schema.sql (runner не меняет чужой DDL)"
        )
    return not existed


async def read_ledger(conn: Any) -> tuple[LedgerRow, ...]:
    """Прочитать все строки учёта (нужна существующая таблица)."""
    _require_conn(conn, "read_ledger")
    try:
        rows = await conn.fetch(_SELECT_LEDGER_SQL)
    except Exception as exc:  # noqa: BLE001 - контекст важнее типа драйвера
        raise LedgerError(
            f"не удалось прочитать {LEDGER_TABLE}: сначала накатите baseline db/pg/schema.sql"
        ) from exc
    return tuple(LedgerRow.from_row(row) for row in rows)


async def plan_status(conn: Any, registry: MigrationRegistry) -> MigrationPlan:
    """План по текущему учёту без записи и без лока (read-only preflight)."""
    if not isinstance(registry, MigrationRegistry):
        raise ValidationError("plan_status: ожидается MigrationRegistry")
    _require_conn(conn, "plan_status")
    if not await _ledger_exists(conn):
        return plan(registry, ())
    return plan(registry, await read_ledger(conn))


@dataclass(frozen=True, slots=True)
class ApplyResult:
    """Итог ``apply_registry``: применённое сейчас, уже бывшее и схема лока."""

    schema: str
    applied: tuple[str, ...]
    already_applied: tuple[str, ...]
    ledger_created: bool

    @property
    def changed(self) -> bool:
        """Применялась ли хоть одна миграция."""
        return bool(self.applied)


async def apply_registry(
    conn: Any,
    registry: MigrationRegistry,
    *,
    now: int | None = None,
) -> ApplyResult:
    """Применить недостающие миграции реестра в одной текущей схеме.

    ``conn`` — **одно** соединение (не пул): advisory-лок живёт на сессии.
    План пересчитывается под локом, каждая миграция пишется одной транзакцией
    вместе с записью версии; при ошибке откатывается только она, лок снимается
    в ``finally``. Несовместимая история — ``HistoryError`` до любых записей.
    """
    _require_conn(conn, "apply_registry")
    if not isinstance(registry, MigrationRegistry):
        raise ValidationError("apply_registry: ожидается MigrationRegistry")
    stamp = _validate_now(now)

    schema = await _current_schema(conn)
    classid, objid = lock_key(schema)
    locked = False
    await conn.fetchval("SELECT pg_advisory_lock($1, $2)", classid, objid)
    locked = True
    try:
        ledger_created = await ensure_ledger(conn)
        current = plan(registry, await read_ledger(conn))
        applied: list[str] = []
        for migration in current.pending:
            async with conn.transaction():
                await conn.execute(migration.sql)
                await conn.execute(_INSERT_LEDGER_SQL, migration.version, stamp, migration.checksum)
            applied.append(migration.version)
            log.debug("pg migration applied: %s", migration.version)
        if applied:
            log.info("pg migrations applied: %s", ", ".join(applied))
        return ApplyResult(
            schema=schema,
            applied=tuple(applied),
            already_applied=current.applied_versions,
            ledger_created=ledger_created,
        )
    finally:
        if locked:
            try:
                await conn.fetchval("SELECT pg_advisory_unlock($1, $2)", classid, objid)
            except Exception:  # noqa: BLE001 - отчёт важнее потери лока
                log.warning("pg migration lock release failed", exc_info=True)


def _require_conn(conn: Any, where: str) -> None:
    """Проверить, что передано похожее на соединение asyncpg."""
    if conn is None or not hasattr(conn, "execute") or not hasattr(conn, "transaction"):
        raise ValidationError(f"{where}: ожидается соединение asyncpg (execute/transaction)")


def _validate_now(now: int | None) -> int:
    """``now`` — unix-время; по умолчанию текущее, иначе положительный int."""
    if now is None:
        return int(time.time())
    if isinstance(now, bool) or not isinstance(now, int) or now <= 0:
        raise ValidationError(f"now: ожидается положительный unix-время int, получено {now!r}")
    return now


async def _current_schema(conn: Any) -> str:
    """Имя схемы для лока: ``current_schema()`` (fallback ``public``)."""
    name = await conn.fetchval("SELECT current_schema()")
    if isinstance(name, str) and name:
        return name
    log.warning("current_schema() пуст — лок берётся для public")
    return "public"


__all__ = [
    "LEGACY_SCHEMA_VERSION",
    "LEDGER_TABLE",
    "LOCK_CLASSID",
    "MAX_VERSION_LENGTH",
    "ApplyResult",
    "HistoryError",
    "LedgerError",
    "LedgerRow",
    "Migration",
    "MigrationPlan",
    "MigrationRegistry",
    "ValidationError",
    "apply_registry",
    "checksum_sql",
    "ensure_ledger",
    "load_migrations",
    "lock_key",
    "plan",
    "plan_status",
    "read_ledger",
    "version_number",
]
