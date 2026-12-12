"""Реестр версий и PG-runner явных упорядоченных миграций.

Модуль ничего не генерирует и не сравнивает схемы: он применяет **приложенные**
SQL-миграции (``Migration``) по одной, в объявленном порядке, и ведёт учёт в уже
существующей таблице ``schema_migrations`` (``version``/``applied_at``/
``checksum``), которую создаёт baseline ``db/pg/schema.sql``. Легаси-строка
``version = 'schema'`` (одна на весь ``schema.sql``) считается допустимой и в
историю версий не входит.

Свойства runner-а:

* весь batch — **одна транзакция PG**: все недостающие миграции применяются
  вместе с записями версий, ошибка или отмена откатывает batch целиком (ранее
  зафиксированные batch-и остаются). Обычные DDL в PG транзакционны, поэтому это
  корректно; ``CONCURRENTLY``/``VACUUM`` отклоняются на входе;
* сериализация — **транзакционный** advisory-лок на текущую схему
  (``pg_advisory_xact_lock``): лок снимает коммит/откат самой PG, поэтому отмена
  или сбой не могут оставить его висеть на сессии пула;
* если после batch соединение всё же осталось в транзакции (прерванный rollback,
  неизвестное состояние), runner синхронно ``terminate()``-ит его: фонового
  ROLLBACK нет, отмена не глотается, первичная ошибка не маскируется;
* runner занимает соединение целиком: если caller уже в транзакции — отказ
  (``ValidationError``), иначе batch молча вложился бы в чужую транзакцию;
* план пересчитывается **под локом**, поэтому второй процесс видит уже
  применённое и ничего не дублирует;
* учёт читается и пишется с явной квалификацией ``"<current_schema>"``:
  при ``search_path`` из нескольких схем runner не возьмёт чужой ledger,
  а пустой ``current_schema()`` — отказ, а не догадка про ``public``;
* неожиданная история — неизвестная версия в учёте, изменённый checksum,
  пропуск в середине (применено ``002`` без ``001``) — это отказ до любых
  записей (``HistoryError``); параметры и реестр проверяются (``ValidationError``).

Использование (хук интеграции, live-вызовов модуль сам не делает)::

    from app.db.schema.versions import apply_registry, load_migrations

    registry = load_migrations(MIGRATIONS_DIR)   # *.sql, версия = stem файла
    result = await apply_registry(conn, registry)   # conn — одно соединение
    result.applied, result.already_applied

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
#: ``END`` не входит: это же слово закрывает ``CASE`` и ``DO $$ … END $$``.
_TX_CONTROL_RE = re.compile(
    r"(?im)^\s*(?:begin|commit|rollback|savepoint|release|start\s+transaction)\b"
)
#: Не транзакционные операторы PG: в обёртке runner-а они упадут непонятно.
_UNTX_RE = re.compile(r"(?i)\b(?:concurrently|vacuum)\b")
#: Комментарии, строки и dollar-quoted тела: их содержимое — не управление tx.
_QUOTED_RE = re.compile(
    r"\$[A-Za-z_]\w*\$.*?\$[A-Za-z_]\w*\$"  # $tag$ … $tag$
    r"|\$\$.*?\$\$"  # $$ … $$
    r"|'(?:[^']|'')*'"  # '…' с ''-экранированием
    r"|--[^\n]*"  # -- комментарий до конца строки
    r"|/\*.*?\*/",  # /* … */
    re.S,
)


def _code_only(sql: str) -> str:
    """SQL без литералов и комментариев — для поиска управляющих операторов."""
    return _QUOTED_RE.sub(" ", sql)


_SCHEMA_SQL = "SELECT current_schema()"
_QUOTED_SCHEMA_SQL = "SELECT quote_ident(current_schema())"
#: Учёт в конкретной схеме: имя таблицы квалифицируется, чужая схема не читается.
_LEDGER_COLUMNS_SQL = """
SELECT column_name
FROM information_schema.columns
WHERE table_schema = $1 AND table_name = $2
"""
_LEDGER_EXISTS_SQL = """
SELECT 1
FROM information_schema.tables
WHERE table_schema = $1 AND table_name = $2
"""


def _create_ledger_sql(quoted: str) -> str:
    """DDL учёта (тот же, что в ``db/pg/schema.sql``) в конкретной схеме."""
    return (
        f"CREATE TABLE IF NOT EXISTS {quoted}.{LEDGER_TABLE} (\n"
        "    version    TEXT        PRIMARY KEY,\n"
        "    applied_at BIGINT      NOT NULL,\n"
        "    checksum   TEXT        NOT NULL DEFAULT ''\n"
        ")"
    )


def _insert_ledger_sql(quoted: str) -> str:
    """INSERT версии в учёт конкретной схемы."""
    return (
        f"INSERT INTO {quoted}.{LEDGER_TABLE} (version, applied_at, checksum)\nVALUES ($1, $2, $3)"
    )


def _select_ledger_sql(quoted: str) -> str:
    """SELECT учёта конкретной схемы (без неоднозначности search_path)."""
    return f"SELECT version, applied_at, checksum FROM {quoted}.{LEDGER_TABLE}"


class ValidationError(ValueError):
    """Некорректный вход runner-а: миграция, реестр, параметр или соединение."""


class HistoryError(ValueError):
    """Учёт ``schema_migrations`` несовместим с объявленным реестром."""


class LedgerError(ValueError):
    """Таблица учёта отсутствует или не имеет нужных колонок."""


class ConnectionStateError(RuntimeError):
    """Batch завершился, но соединение осталось грязным и было terminate()-нуто."""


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
    весь batch в одну транзакцию.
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
        code = _code_only(self.sql)
        if _TX_CONTROL_RE.search(code):
            raise ValidationError(
                f"миграция {self.version}: BEGIN/COMMIT/ROLLBACK запрещены —"
                " транзакцию открывает runner"
            )
        if _UNTX_RE.search(code):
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


@dataclass(frozen=True, slots=True)
class _LedgerTarget:
    """Схема учёта: сырое имя (для ``information_schema``) и кавычённое (для SQL)."""

    schema: str
    quoted: str


async def _ledger_target(conn: Any) -> _LedgerTarget:
    """Схема, в которой живёт учёт: ``current_schema()`` без догадок про public."""
    name = await conn.fetchval(_SCHEMA_SQL)
    quoted = await conn.fetchval(_QUOTED_SCHEMA_SQL)
    if not isinstance(name, str) or not name.strip():
        raise ValidationError(
            "current_schema() пуст: search_path не задаёт схему — runner не угадывает public"
        )
    if not isinstance(quoted, str) or not quoted.strip():
        raise ValidationError("quote_ident(current_schema()) вернул пустое имя схемы")
    return _LedgerTarget(schema=name, quoted=quoted)


async def _ledger_exists(conn: Any, target: _LedgerTarget) -> bool:
    """Есть ли таблица учёта именно в этой схеме (read-only)."""
    found = await conn.fetchval(_LEDGER_EXISTS_SQL, target.schema, LEDGER_TABLE)
    return found is not None


async def _ensure_ledger(conn: Any, target: _LedgerTarget) -> bool:
    """Создать/проверить учёт в выбранной схеме; своей транзакции не открывает."""
    existed = await _ledger_exists(conn, target)
    if not existed:
        await conn.execute(_create_ledger_sql(target.quoted))
    columns = await conn.fetch(_LEDGER_COLUMNS_SQL, target.schema, LEDGER_TABLE)
    names = {row["column_name"] for row in columns}
    missing = {"version", "applied_at", "checksum"} - names
    if missing:
        raise LedgerError(
            f"{target.quoted}.{LEDGER_TABLE}: нет колонок {sorted(missing)} — накатите baseline"
            " db/pg/schema.sql (runner не меняет чужой DDL)"
        )
    return not existed


async def ensure_ledger(conn: Any) -> bool:
    """Создать таблицу учёта, если её нет; вернуть ``True`` при создании.

    DDL совпадает с ``db/pg/schema.sql`` (``checksum`` обязателен) и адресуется
    явной схемой ``current_schema()``. Существующая таблица без ``checksum`` —
    ``LedgerError``: тихо терять проверку истории нельзя, лечится накаткой
    baseline-схемы. Вызывать лучше вне чужой транзакции: ``apply_registry``
    делает это сам под своим batch-локом.
    """
    _require_conn(conn, "ensure_ledger")
    target = await _ledger_target(conn)
    async with conn.transaction():
        return await _ensure_ledger(conn, target)


async def _read_ledger(conn: Any, target: _LedgerTarget) -> tuple[LedgerRow, ...]:
    """Прочитать учёт именно из ``target`` (без разрешения через search_path)."""
    try:
        rows = await conn.fetch(_select_ledger_sql(target.quoted))
    except Exception as exc:  # noqa: BLE001 - контекст важнее типа драйвера
        raise LedgerError(
            f"не удалось прочитать {target.quoted}.{LEDGER_TABLE}:"
            " сначала накатите baseline db/pg/schema.sql"
        ) from exc
    return tuple(LedgerRow.from_row(row) for row in rows)


async def read_ledger(conn: Any) -> tuple[LedgerRow, ...]:
    """Прочитать все строки учёта текущей схемы (таблица должна существовать)."""
    _require_conn(conn, "read_ledger")
    return await _read_ledger(conn, await _ledger_target(conn))


async def plan_status(conn: Any, registry: MigrationRegistry) -> MigrationPlan:
    """План по учёту текущей схемы без записи и без лока (read-only preflight)."""
    if not isinstance(registry, MigrationRegistry):
        raise ValidationError("plan_status: ожидается MigrationRegistry")
    _require_conn(conn, "plan_status")
    target = await _ledger_target(conn)
    if not await _ledger_exists(conn, target):
        return plan(registry, ())
    return plan(registry, await _read_ledger(conn, target))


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
    """Применить недостающие миграции реестра в текущей схеме.

    ``conn`` — **одно** соединение (не пул) вне чужой транзакции: runner сам
    открывает batch-транзакцию. Недостающие миграции, записи учёта и
    транзакционный advisory-лок входят в неё одной единицей: ошибка или отмена
    откатывает batch целиком (ранее зафиксированные batch-и остаются), лок
    снимается откатом PG. Несовместимая история — ``HistoryError`` до DDL.

    После выхода из batch соединение обязано быть вне транзакции. Если отмена
    или сбой оставили его в транзакции (или состояние не проверяется), runner
    синхронно ``terminate()``-ит соединение — в пул оно не вернётся; первичная
    ошибка при этом не маскируется, ``CancelledError`` не глотается.
    """
    _require_conn(conn, "apply_registry")
    if not isinstance(registry, MigrationRegistry):
        raise ValidationError("apply_registry: ожидается MigrationRegistry")
    stamp = _validate_now(now)
    _require_idle(conn, "apply_registry")
    target = await _ledger_target(conn)
    classid, objid = lock_key(target.schema)
    applied: list[str] = []
    already: tuple[str, ...] = ()
    ledger_created = False
    try:
        # ``read_committed`` фиксирует семантику: после ожидания лока следующий
        # SELECT учёта обязан увидеть коммит первого мигрирующего, даже если
        # сессия настроена на repeatable read.
        async with conn.transaction(isolation="read_committed"):
            # xact-лок снимается коммитом/откатом самой PG, а не unlock-вызовом:
            # отмена на acquisition или в cleanup не оставит лок на сессии пула.
            await conn.fetchval("SELECT pg_advisory_xact_lock($1, $2)", classid, objid)
            ledger_created = await _ensure_ledger(conn, target)
            current = plan(registry, await _read_ledger(conn, target))
            for migration in current.pending:
                await conn.execute(migration.sql)
                await conn.execute(
                    _insert_ledger_sql(target.quoted),
                    migration.version,
                    stamp,
                    migration.checksum,
                )
                applied.append(migration.version)
            already = current.applied_versions
    except BaseException:
        # Отмену и первичную ошибку не глотаем и не маскируем: только страхуем
        # соединение от повторного использования.
        _finish_batch(conn, "apply_registry", fatal=False)
        raise
    _finish_batch(conn, "apply_registry", fatal=True)
    if applied:
        log.info("pg migrations applied: %s", ", ".join(applied))
    return ApplyResult(
        schema=target.schema,
        applied=tuple(applied),
        already_applied=already,
        ledger_created=ledger_created,
    )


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


def _in_transaction(conn: Any) -> bool:
    """Открыта ли транзакция на соединении (asyncpg ``is_in_transaction``)."""
    checker = getattr(conn, "is_in_transaction", None)
    if not callable(checker):
        raise ValidationError(
            "соединение без is_in_transaction(): нельзя убедиться, что caller не в транзакции"
        )
    try:
        return bool(checker())
    except Exception as exc:  # noqa: BLE001 - состояние соединения неизвестно
        raise ValidationError("не удалось проверить состояние транзакции соединения") from exc


def _require_idle(conn: Any, where: str) -> None:
    """Отказать, если caller уже в транзакции: batch не вкладывается в неё."""
    if _in_transaction(conn):
        raise ValidationError(
            f"{where}: соединение уже в транзакции — runner не вкладывает batch в caller tx"
        )


def _dirty_reason(conn: Any) -> str | None:
    """Почему соединение нельзя возвращать в пул; ``None`` — чисто.

    Неизвестное состояние трактуется как грязное: лучше убить соединение, чем
    отдать в пул транзакцию с удерживаемым xact-локом.
    """
    try:
        active = _in_transaction(conn)
    except ValidationError as exc:
        return f"состояние транзакции не проверено: {exc}"
    return "соединение осталось в транзакции" if active else None


def _finish_batch(conn: Any, where: str, *, fatal: bool) -> None:
    """Гарантировать, что соединение вне транзакции, иначе ``terminate()``.

    Фонового ROLLBACK нет: caller может сразу вернуть ``conn`` в пул, поэтому
    единственная безопасная реакция — синхронно закрыть соединение. ``fatal``
    (успешный путь) превращает грязное состояние в ``ConnectionStateError``;
    при уже летящей первичной ошибке/отмене ничего не подменяется.
    """
    reason = _dirty_reason(conn)
    if reason is None:
        return
    _terminate(conn, where, reason)
    if fatal:
        raise ConnectionStateError(
            f"{where}: {reason} — соединение terminate()-нуто, batch не подтверждён"
        )


def _terminate(conn: Any, where: str, reason: str) -> None:
    """Синхронно закрыть соединение (asyncpg ``Connection``/``PoolConnectionProxy``)."""
    log.critical("%s: %s — terminate() соединения", where, reason)
    terminate = getattr(conn, "terminate", None)
    if not callable(terminate):
        log.critical("%s: нет terminate(); соединение нельзя гарантированно очистить", where)
        return
    try:
        terminate()
    except Exception:  # noqa: BLE001 - закрытие best effort, первичную ошибку не маскируем
        log.critical("%s: terminate() не сработал", where, exc_info=True)


__all__ = [
    "LEGACY_SCHEMA_VERSION",
    "LEDGER_TABLE",
    "LOCK_CLASSID",
    "MAX_VERSION_LENGTH",
    "ApplyResult",
    "ConnectionStateError",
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
