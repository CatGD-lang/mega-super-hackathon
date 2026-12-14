"""Тесты мигратора SQLite → PostgreSQL: ``scripts/migrate_to_pg.py``.

Проверяем то, ради чего мигратор существует: полный перенос всех таблиц,
совпадение счётчиков и sha256-дайджестов (``--verify``), идемпотентность
повторного запуска, ``--dry-run``/``--truncate``/``--tables``, ресинк
identity-последовательностей и конвертацию типов (bool, JSONB, epoch).

Источник — временная SQLite-база: схема из ``migrations/`` + синтетические
данные ``bench.synthetic.populate_sqlite`` (маленький профиль) + рукописные
строки в таблицах, которых в синтетике нет (``app/**`` не трогаем).

Тесты, которым нужен PostgreSQL, помечены ``@pg_required`` и скипаются без
``SHIELD_PG_DSN``. Чистые хелперы (``to_bool``/``keyset_where``/…)
проверяются без БД.

Внимание: PG-тесты делят одну базу, поэтому порядок в файле важен — сначала
«читающие» проверки состояния после полного переноса, затем мутирующие
(``--truncate``, ``--tables``, подмена строки).
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import sys
import time
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
for _extra in (ROOT, ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import migrate_to_pg  # noqa: E402

from app.db.database import connect, init_db  # noqa: E402
from bench.synthetic import SyntheticConfig, populate_sqlite  # noqa: E402
from tests.pg_support import PG_DSN, available, driver_kind  # noqa: E402

#: PG-тесты требуют DSN и драйвер asyncpg (мигратор умеет только его).
pg_required = pytest.mark.skipif(
    not available() or driver_kind() != "asyncpg",
    reason="нужен SHIELD_PG_DSN и драйвер asyncpg",
)


@pytest.fixture(autouse=True)
def _relax_pg_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Поднять таймауты asyncpg в тестах.

    PG-сервер общий с другими агентами: под нагрузкой может долго идти как
    установка соединения, так и один TRUNCATE. Для проверки логики переноса
    (а не таймаутов) даём запас; жёсткие таймауты мигратора отмечены в отчёте
    как ограничение. Модульный fixture ``transfer`` сюда не попадает (он
    создаётся раньше), поэтому ``_run_cli`` патчит пул сам.
    """
    if not available() or driver_kind() != "asyncpg":
        return
    import asyncpg

    monkeypatch.setattr(asyncpg, "create_pool", _relaxed_create_pool(asyncpg.create_pool))


def _relaxed_create_pool(real: Any) -> Any:
    """Обёртка ``asyncpg.create_pool`` с запасом по таймаутам для общего PG."""

    def create_pool(*args: Any, **kwargs: Any) -> Any:
        kwargs["command_timeout"] = max(kwargs.get("command_timeout") or 0, 600)
        kwargs["timeout"] = max(kwargs.get("timeout") or 0, 180)
        return real(*args, **kwargs)

    return create_pool


#: Маленький профиль синтетики: покрывает все таблицы генератора, но быстрый.
NOW = 1_700_000_000
CHATS = 3
EVENTS_PER_CHAT = 10
USERS_PER_CHAT = 4
SEED = 4242
BATCH = 5

#: Таблицы мигратора в порядке FK (тот же список, что уходит в приёмник).
TABLE_NAMES = tuple(spec.name for spec in migrate_to_pg.TABLES)

#: Чат, которого нет в синтетике: нужен для проверки bool/«выключенного» чата.
OFF_CHAT_ID = -777_000_111
#: Явные id в источнике: после переноса identity должна встать за ними.
WARNING_ID = 100
REPORT_ID = 9
PENDING_ID = 7
ORG_ID = 1

#: Строка сводки: «table  source  copied  dst  ok».
SUMMARY_RE = re.compile(r"^([a-z_]+) +(\d+) +(\d+) +(\d+)  (\S+)$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Хелперы: источник данных и приёмник
# ---------------------------------------------------------------------------


async def _insert_extra_rows(conn: Any, chat_id: int) -> None:
    """Дописать строки в таблицы, которых нет в синтетическом профиле.

    Нужны, чтобы мигратор прошёл по всем 21 таблице и по «непривычным» типам:
    bool (``enabled``), JSONB (``options_json``/``permissions_json``), REAL
    (``weight``), текст PK (``portal_sessions.token``) и identity с явными id.
    """
    async with conn.execute("SELECT id FROM events ORDER BY id LIMIT 1") as cursor:
        row = await cursor.fetchone()
    event_id = int(row[0])

    statements: list[tuple[str, tuple[Any, ...]]] = [
        (
            "INSERT INTO chats (chat_id, title, enabled, mode, first_message_action, "
            "edit_policy, log_channel_id, org_id, added_by, created_at, updated_at) "
            "VALUES (?, ?, 0, 'off', 'none', 'ignore', NULL, NULL, NULL, ?, ?)",
            (OFF_CHAT_ID, "Выключенный чат", NOW - 1000, NOW - 900),
        ),
        (
            "INSERT INTO chat_filters (chat_id, detector, enabled, weight, threshold, "
            'options_json) VALUES (?, \'links\', 1, 0.75, 40, \'{"a": 1, "b": "текст"}\')',
            (chat_id,),
        ),
        (
            "INSERT INTO chat_filters (chat_id, detector, enabled, weight, threshold, "
            "options_json) VALUES (?, 'spam', 0, 1.5, NULL, '{}')",
            (chat_id,),
        ),
        (
            "INSERT INTO whitelist (chat_id, user_id, added_by, reason, created_at) "
            "VALUES (?, 555001, NULL, 'свой человек', ?)",
            (chat_id, NOW - 500),
        ),
        (
            "INSERT INTO settings (key, value, updated_at) VALUES ('panel_mode', 'auto', ?)",
            (NOW - 100,),
        ),
        (
            "INSERT INTO warnings (id, chat_id, user_id, moderator_id, rule_id, reason, "
            "created_at, expires_at, revoked_at) VALUES (?, ?, 555002, NULL, 'spam_caps', "
            "'флуд', ?, ?, NULL)",
            (WARNING_ID, chat_id, NOW - 400, NOW + 1000),
        ),
        (
            "INSERT INTO pending_deletes (id, chat_id, message_id, delete_at, created_at) "
            "VALUES (?, ?, 900001, ?, ?)",
            (PENDING_ID, chat_id, NOW + 30, NOW - 10),
        ),
        (
            "INSERT INTO reports (id, chat_id, message_id, reporter_id, target_id, event_id, "
            "created_at) VALUES (?, ?, 900002, 555003, 555004, ?, ?)",
            (REPORT_ID, chat_id, event_id, NOW - 200),
        ),
        (
            "INSERT INTO lockdowns (chat_id, kind, until, permissions_json, kicked, "
            "created_by, created_at) VALUES (?, 'ro', ?, "
            '\'{"send_messages": false, "invite_users": true}\', 3, NULL, ?)',
            (chat_id, NOW + 600, NOW - 300),
        ),
        (
            "INSERT INTO incident_texts (event_id, chat_id, text, created_at) "
            "VALUES (?, ?, 'Спам-рассылка в 12:00', ?)",
            (event_id, chat_id, NOW - 200),
        ),
        (
            "INSERT INTO portal_accounts (telegram_id, email, password_hash, created_at) "
            "VALUES (555000111, 'owner@example.com', 'argon2-hash', ?)",
            (NOW - 1000,),
        ),
        (
            "INSERT INTO portal_orgs (id, owner_telegram_id, name, created_at) "
            "VALUES (?, 555000111, 'ООО «Ромашка»', ?)",
            (ORG_ID, NOW - 900),
        ),
        (
            "INSERT INTO portal_members (org_id, telegram_id, role_key, created_at) "
            "VALUES (?, 555000111, 'owner', ?)",
            (ORG_ID, NOW - 800),
        ),
        (
            "INSERT INTO portal_roles (org_id, key, name, perms, created_at) "
            "VALUES (?, 'auditor', 'Аудитор', '[\"read\"]', ?)",
            (ORG_ID, NOW - 700),
        ),
        (
            "INSERT INTO portal_codes (code, org_id, kind, role_key, telegram_id, "
            "created_at, expires_at, used_at) VALUES ('CODE-ALPHA', ?, 'invite', "
            "'auditor', NULL, ?, ?, NULL)",
            (ORG_ID, NOW - 600, NOW + 3600),
        ),
    ]
    # Токены в разном регистре: порядок обхода в PG идёт побайтово (COLLATE "C"),
    # как BINARY в SQLite — иначе keyset-чанки потеряли бы часть строк.
    for token in ("abc", "Abc", "ABC", "zzz"):
        statements.append(
            (
                "INSERT INTO portal_sessions (token, telegram_id, active_org_id, "
                "created_at, expires_at) VALUES (?, 555000111, NULL, ?, ?)",
                (token, NOW - 500, NOW + 7200),
            )
        )

    for sql, params in statements:
        await conn.execute(sql, params)
    await conn.commit()


async def _build_source(path: Path) -> None:
    """Собрать временную SQLite-базу: схема из ``migrations/`` + данные."""
    conn = await connect(path)
    try:
        await init_db(conn)
        cfg = SyntheticConfig(
            chats=CHATS,
            events_per_chat=EVENTS_PER_CHAT,
            users_per_chat=USERS_PER_CHAT,
            seed=SEED,
            now=NOW,
        )
        await populate_sqlite(conn, cfg, batch=4)
        async with conn.execute("SELECT chat_id FROM chats ORDER BY chat_id") as cursor:
            chat_id = int((await cursor.fetchone())[0])
        await _insert_extra_rows(conn, chat_id)
    finally:
        await conn.close()


async def _build_empty_source(path: Path) -> None:
    """SQLite-база только со схемой (для проверок пустых таблиц)."""
    conn = await connect(path)
    try:
        await init_db(conn)
    finally:
        await conn.close()


async def _pool() -> Any:
    """Пул asyncpg к приёмнику (с ретраями: PG-сервер общий и нагруженный)."""
    import asyncpg

    last: BaseException | None = None
    for attempt in range(4):
        try:
            return await asyncpg.create_pool(PG_DSN, min_size=1, max_size=2, timeout=180)
        except (TimeoutError, OSError) as exc:
            last = exc
            if attempt < 3:
                await asyncio.sleep(5 * (attempt + 1))
    raise last if last is not None else RuntimeError("не удалось создать пул PG")


async def _truncate_pg(tables: Any = TABLE_NAMES) -> None:
    """Очистить приёмник, чтобы тесты не зависели от прошлых прогонов."""
    pool = await _pool()
    try:
        await migrate_to_pg.truncate_tables(pool, tables)
    finally:
        await pool.close()


async def _pg_execute(sql: str, *params: Any) -> None:
    """Выполнить запись в приёмнике (вставки «мусора» и восстановление)."""
    pool = await _pool()
    try:
        await pool.execute(sql, *params)
    finally:
        await pool.close()


async def _pg_fetch(sql: str, *params: Any) -> list[dict[str, Any]]:
    """Прочитать строки приёмника как словари."""
    pool = await _pool()
    try:
        return [dict(row) for row in await pool.fetch(sql, *params)]
    finally:
        await pool.close()


async def _pg_value(sql: str, *params: Any) -> Any:
    """Прочитать одно значение из приёмника."""
    pool = await _pool()
    try:
        return await pool.fetchval(sql, *params)
    finally:
        await pool.close()


async def _counts(sqlite_path: Path) -> dict[str, tuple[int, int]]:
    """Строк «источник/приёмник» по каждой таблице мигратора."""
    conn = await connect(sqlite_path)
    pool = await _pool()
    try:
        result: dict[str, tuple[int, int]] = {}
        for spec in migrate_to_pg.TABLES:
            async with conn.execute(f'SELECT COUNT(*) FROM "{spec.name}"') as cursor:
                row = await cursor.fetchone()
            result[spec.name] = (
                int(row[0]),
                int(await migrate_to_pg._count_target(pool, spec.name)),
            )
        return result
    finally:
        await conn.close()
        await pool.close()


#: Ошибки, после которых CLI-прогон имеет смысл повторить (общий PG под нагрузкой).
RETRYABLE_ERRORS = ("TimeoutError", "ConnectionError", "InterfaceError", "CannotConnectNowError")


def _run_cli(sqlite_path: Path, *extra: str, attempts: int = 4) -> tuple[int, str]:
    """Запустить CLI мигратора в этом же процессе, поймав stdout и код возврата.

    Под нагрузкой на общий PG прогон может упасть по таймауту соединения;
    перенос идемпотентен (``ON CONFLICT``/``--truncate``), поэтому повтор
    безопасен. Таймауты пула поднимаются здесь же: модульный fixture
    ``transfer`` создаётся раньше, чем срабатывает autouse-фикстура.
    """
    import asyncpg

    last_code, last_output = 1, ""
    for attempt in range(attempts):
        argv = ["--sqlite", str(sqlite_path), "--dsn", PG_DSN, "--quiet", *extra]
        buffer = io.StringIO()
        with patch.object(asyncpg, "create_pool", _relaxed_create_pool(asyncpg.create_pool)):
            with redirect_stdout(buffer):
                last_code = migrate_to_pg.main(argv)
        last_output = buffer.getvalue()
        retryable = any(marker in last_output for marker in RETRYABLE_ERRORS)
        if last_code == 0 or not retryable:
            return last_code, last_output
        if attempt + 1 < attempts:
            time.sleep(15 * (attempt + 1))
    return last_code, last_output


def _summary(output: str) -> dict[str, tuple[int, int, int, str]]:
    """Разобрать сводку «table | source | copied | dst | ok» из stdout."""
    return {
        match[0]: (int(match[1]), int(match[2]), int(match[3]), match[4])
        for match in SUMMARY_RE.findall(output)
    }


@dataclass
class Transfer:
    """Результат однократного полного переноса, которым пользуются тесты."""

    sqlite: Path
    code: int
    output: str
    counts: dict[str, tuple[int, int]]


async def _sqlite_rows(path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Прочитать строки источника как словари."""
    conn = await connect(path)
    try:
        async with conn.execute(sql, params) as cursor:
            return [dict(row) for row in await cursor.fetchall()]
    finally:
        await conn.close()


async def _sqlite_value(path: Path, sql: str, params: tuple[Any, ...] = ()) -> Any:
    """Прочитать одно значение из источника."""
    rows = await _sqlite_rows(path, sql, params)
    return next(iter(rows[0].values())) if rows else None


async def _collect(chunks: Any) -> list[tuple[Any, ...]]:
    """Склеить чанки итератора мигратора в один список строк."""
    rows: list[tuple[Any, ...]] = []
    async for chunk in chunks:
        rows.extend(chunk)
    return rows


# ---------------------------------------------------------------------------
# Полный перенос: один запуск CLI на весь модуль
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def transfer(tmp_path_factory: pytest.TempPathFactory) -> Transfer:
    """Собрать источник и один раз перенести его в PG (``--truncate --verify``)."""
    path = tmp_path_factory.mktemp("migrate") / "bot.db"
    asyncio.run(_build_source(path))
    asyncio.run(_truncate_pg())
    code, output = _run_cli(path, "--truncate", "--verify")
    counts = asyncio.run(_counts(path))
    return Transfer(sqlite=path, code=code, output=output, counts=counts)


@pg_required
def test_full_transfer_exits_zero_and_verifies(transfer: Transfer) -> None:
    """Полный перенос: код возврата 0, все таблицы в сводке помечены ``ok``."""
    assert transfer.code == 0, transfer.output
    assert "сверка: всё совпало" in transfer.output
    summary = _summary(transfer.output)
    assert set(TABLE_NAMES) <= set(summary)
    for name, (_source, _copied, _dst, mark) in summary.items():
        assert mark == "ok", f"{name}: {mark}"


@pg_required
def test_full_transfer_copies_every_table(transfer: Transfer) -> None:
    """По каждой таблице: в источнике непусто, в приёмнике ровно столько же."""
    for name in TABLE_NAMES:
        source, dst = transfer.counts[name]
        assert source > 0, f"{name}: пусто в источнике, перенос не проверить"
        assert dst == source, f"{name}: в приёмнике {dst}, в источнике {source}"


@pg_required
async def test_verify_digests_match_for_every_table(transfer: Transfer) -> None:
    """``--verify``: count и sha256-дайджест совпадают по всем таблицам.

    Чанк намеренно маленький (``batch=5``): проверяется keyset-обход в обе
    стороны, в том числе по числовым PK (регрессия на ``COLLATE`` по BIGINT).
    """
    conn = await connect(transfer.sqlite)
    pool = await _pool()
    try:
        counts = await migrate_to_pg.verify_counts(conn, pool)
        digests = await migrate_to_pg.verify_checksums(conn, pool, batch=BATCH)
    finally:
        await conn.close()
        await pool.close()

    assert set(digests) == set(TABLE_NAMES)
    for name in TABLE_NAMES:
        src_rows, dst_rows = counts[name]
        s_rows, s_hash, d_rows, d_hash = digests[name]
        assert (s_rows, d_rows) == (src_rows, dst_rows), f"{name}: счётчики"
        assert s_rows > 0
        assert s_hash == d_hash, f"{name}: дайджесты источника и приёмника разошлись"


@pg_required
async def test_portal_email_is_transferred(transfer: Transfer) -> None:
    """Email аккаунта — обычная колонка пересечения: переносится и сверяется.

    Старые аккаунты без почты (``email IS NULL``) переносятся как есть —
    ``NULL`` не ошибка, вход по Telegram ID продолжает работать.
    """
    rows = await _pg_fetch(
        "SELECT telegram_id, email FROM portal_accounts WHERE telegram_id = 555000111"
    )
    assert rows == [{"telegram_id": 555000111, "email": "owner@example.com"}]
    source = await _sqlite_rows(
        transfer.sqlite,
        "SELECT email FROM portal_accounts WHERE telegram_id = ?",
        (555000111,),
    )
    assert source[0]["email"] == rows[0]["email"]


@pg_required
async def test_bool_and_epoch_columns_are_converted(transfer: Transfer) -> None:
    """INTEGER 0/1 → BOOLEAN, unix-секунды остаются BIGINT-секундами."""
    chats = await _pg_fetch(
        "SELECT chat_id, title, enabled, mode, log_channel_id, created_at "
        "FROM chats ORDER BY chat_id"
    )
    by_id = {row["chat_id"]: row for row in chats}
    off = by_id[OFF_CHAT_ID]
    assert off["enabled"] is False, "enabled=0 должен стать false"
    assert off["mode"] == "off"
    assert off["title"] == "Выключенный чат"
    assert off["log_channel_id"] is None
    assert off["created_at"] == NOW - 1000
    assert all(isinstance(row["enabled"], bool) for row in chats)
    assert any(row["enabled"] is True for row in chats)

    for row in await _pg_fetch(
        "SELECT chat_id, user_id, first_seen, last_seen FROM seen_users "
        "ORDER BY chat_id, user_id LIMIT 3"
    ):
        source = await _sqlite_rows(
            transfer.sqlite,
            "SELECT first_seen, last_seen FROM seen_users WHERE chat_id = ? AND user_id = ?",
            (row["chat_id"], row["user_id"]),
        )
        assert (row["first_seen"], row["last_seen"]) == (
            source[0]["first_seen"],
            source[0]["last_seen"],
        )


@pg_required
async def test_json_columns_become_jsonb(transfer: Transfer) -> None:
    """TEXT с JSON → JSONB: объекты/массивы не перепутаны и не потеряны."""
    filters = await _pg_fetch(
        "SELECT detector, enabled, weight, options_json, "
        "jsonb_typeof(options_json) AS kind FROM chat_filters ORDER BY detector"
    )
    assert [row["detector"] for row in filters] == ["links", "spam"]
    links, spam = filters
    assert links["enabled"] is True
    assert links["weight"] == pytest.approx(0.75)
    assert links["kind"] == "object"
    assert json.loads(links["options_json"]) == {"a": 1, "b": "текст"}
    assert spam["enabled"] is False
    assert json.loads(spam["options_json"]) == {}

    events = await _pg_fetch(
        "SELECT id, findings, jsonb_typeof(findings) AS kind FROM events "
        "WHERE verdict <> 'allow' ORDER BY id LIMIT 1"
    )
    assert events and events[0]["kind"] == "array"
    source = await _sqlite_rows(
        transfer.sqlite,
        "SELECT findings_json FROM events WHERE id = ?",
        (events[0]["id"],),
    )
    assert json.loads(events[0]["findings"]) == json.loads(source[0]["findings_json"])

    lockdowns = await _pg_fetch(
        "SELECT permissions_json, jsonb_typeof(permissions_json) AS kind FROM lockdowns"
    )
    assert lockdowns[0]["kind"] == "object"
    assert json.loads(lockdowns[0]["permissions_json"]) == {
        "send_messages": False,
        "invite_users": True,
    }


@pg_required
async def test_nulls_are_preserved(transfer: Transfer) -> None:
    """NULL в источнике остаётся NULL в приёмнике (а не 0/''/{})."""
    pairs = (
        ("chats", "log_channel_id"),
        ("seen_users", "joined_at"),
        ("warnings", "moderator_id"),
        ("punishments", "until"),
        ("portal_codes", "used_at"),
    )
    for table, column in pairs:
        src_nulls = await _sqlite_value(
            transfer.sqlite, f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" IS NULL'
        )
        dst_nulls = await _pg_value(f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" IS NULL')
        assert int(src_nulls) == int(dst_nulls), f"{table}.{column}: NULL потерялись"
    # Проверка не должна быть пустой: в warnings.moderator_id NULL реально есть.
    assert int(await _pg_value('SELECT COUNT(*) FROM "warnings"')) > 0


@pg_required
async def test_text_primary_key_rows_survive_chunked_iteration(transfer: Transfer) -> None:
    """Текстовый PK обходится побайтово: ``batch=1`` не теряет и не дублирует строки."""
    conn = await connect(transfer.sqlite)
    pool = await _pool()
    try:
        spec = migrate_to_pg.SPECS["portal_sessions"]
        plan = migrate_to_pg.plan_columns(
            spec,
            await migrate_to_pg._sqlite_columns(conn, spec.name),
            await migrate_to_pg._pg_columns(pool, spec.name),
        )
        collatable = await migrate_to_pg._pg_text_columns(pool, spec.name)
        assert "token" in collatable
        rows = await _collect(
            migrate_to_pg._iter_target(pool, spec, plan, batch=1, collatable=collatable)
        )
    finally:
        await conn.close()
        await pool.close()

    tokens = [row[0] for row in rows]
    assert set(tokens) == {"abc", "Abc", "ABC", "zzz"}
    assert len(tokens) == len(set(tokens))
    assert tokens == sorted(tokens), "порядок обхода должен быть побайтовым (C)"


@pg_required
async def test_identity_resync_lets_new_rows_insert(transfer: Transfer) -> None:
    """После явных id последовательность сдвинута: INSERT бота не ловит конфликт PK."""
    pool = await _pool()
    try:
        new_warning = await pool.fetchval(
            "INSERT INTO warnings (chat_id, user_id, reason, created_at) "
            "VALUES ($1, $2, '', $3) RETURNING id",
            OFF_CHAT_ID,
            555_009,
            NOW,
        )
        new_org = await pool.fetchval(
            "INSERT INTO portal_orgs (owner_telegram_id, name, created_at) "
            "VALUES ($1, $2, $3) RETURNING id",
            555_000_112,
            "Новая организация",
            NOW,
        )
        new_report = await pool.fetchval(
            "INSERT INTO reports (chat_id, message_id, reporter_id, target_id, created_at) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            OFF_CHAT_ID,
            900_003,
            555_010,
            555_011,
            NOW,
        )
        new_pending = await pool.fetchval(
            "INSERT INTO pending_deletes (chat_id, message_id, delete_at, created_at) "
            "VALUES ($1, $2, $3, $4) RETURNING id",
            OFF_CHAT_ID,
            900_004,
            NOW + 60,
            NOW,
        )
    finally:
        # Убираем за собой: последующие тесты сверяют счётчики с источником.
        await pool.execute("DELETE FROM warnings WHERE id > $1", WARNING_ID)
        await pool.execute("DELETE FROM reports WHERE id > $1", REPORT_ID)
        await pool.execute("DELETE FROM pending_deletes WHERE id > $1", PENDING_ID)
        await pool.execute("DELETE FROM portal_orgs WHERE id > $1", ORG_ID)
        await pool.close()

    assert new_warning == WARNING_ID + 1
    assert new_org == ORG_ID + 1
    assert new_report == REPORT_ID + 1
    assert new_pending == PENDING_ID + 1


# ---------------------------------------------------------------------------
# Идемпотентность и режимы CLI (мутируют состояние после полного переноса)
# ---------------------------------------------------------------------------


@pg_required
def test_second_run_without_truncate_is_idempotent(transfer: Transfer) -> None:
    """Повторный запуск без ``--truncate``: ни дублей, ни потерь.

    ``copied`` в сводке считает отправленные строки, а не вставленные, поэтому
    на втором прогоне он не нулевой — сверяем именно ``dst`` с источником.
    """
    code, output = _run_cli(transfer.sqlite)
    assert code == 0, output
    assert "сверка" not in output

    summary = _summary(output)
    for name, (source, _copied, dst, mark) in summary.items():
        assert mark == "ok", f"{name}: {mark}"
        assert dst == source, f"{name}: после второго прогона {dst} != {source}"

    counts = asyncio.run(_counts(transfer.sqlite))
    assert counts == transfer.counts


@pg_required
def test_dry_run_reports_without_writing(transfer: Transfer) -> None:
    """``--dry-run`` ничего не пишет и на заполненном источнике возвращает 0."""
    before = asyncio.run(_counts(transfer.sqlite))
    code, output = _run_cli(transfer.sqlite, "--dry-run")
    after = asyncio.run(_counts(transfer.sqlite))

    assert code == 0, output
    assert "dry-run" in output
    assert "ничего не записано" in output
    assert after == before, "dry-run изменил приёмник"

    summary = _summary(output)
    assert set(TABLE_NAMES) <= set(summary)
    for name, (source, copied, dst, mark) in summary.items():
        assert copied == 0, f"{name}: dry-run что-то записал"
        assert dst == source
        assert mark == "ok", f"{name}: {mark}"


@pg_required
def test_dry_run_on_empty_source_reports_divergence(transfer: Transfer, tmp_path: Path) -> None:
    """Характеризация: пустая таблица в ``--dry-run`` даёт код 1.

    ``copy_table`` в dry-run ставит ``ok = source > 0``, поэтому пустой источник
    выглядит как «расхождение», хотя писать нечего. Это известное ограничение
    мигратора, а не ошибка переноса; тест фиксирует текущее поведение.
    """
    empty = tmp_path / "empty.db"
    asyncio.run(_build_empty_source(empty))
    code, output = _run_cli(empty, "--dry-run", "--tables", "chats")
    assert code == 1, output
    assert "РАСХОЖДЕНИЕ" in output


@pg_required
def test_tables_flag_touches_only_selected_tables(transfer: Transfer) -> None:
    """``--tables chats`` не трогает прочие таблицы приёмника."""
    garbage = "p3-garbage-row"
    asyncio.run(
        _pg_execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ($1, 'x', $2) "
            "ON CONFLICT (key) DO NOTHING",
            garbage,
            NOW,
        )
    )
    try:
        code, output = _run_cli(transfer.sqlite, "--tables", "chats", "--verify")
        assert code == 0, output
        summary = _summary(output)
        assert set(summary) == {"chats"}, "в сводку попали невыбранные таблицы"
        left = int(asyncio.run(_pg_value("SELECT COUNT(*) FROM settings WHERE key = $1", garbage)))
        assert left == 1, "невыбранная таблица settings была очищена"
        counts = asyncio.run(_counts(transfer.sqlite))
        assert counts["chats"] == transfer.counts["chats"]
    finally:
        asyncio.run(_pg_execute("DELETE FROM settings WHERE key = $1", garbage))


@pg_required
def test_truncate_flag_removes_stale_rows(transfer: Transfer) -> None:
    """``--truncate`` чистит приёмник перед копированием выбранных таблиц."""
    garbage = "p3-stale-row"
    asyncio.run(
        _pg_execute(
            "INSERT INTO settings (key, value, updated_at) VALUES ($1, 'stale', $2) "
            "ON CONFLICT (key) DO NOTHING",
            garbage,
            NOW,
        )
    )
    code, output = _run_cli(transfer.sqlite, "--truncate", "--tables", "settings", "--verify")
    assert code == 0, output
    left = int(asyncio.run(_pg_value("SELECT COUNT(*) FROM settings WHERE key = $1", garbage)))
    assert left == 0, "TRUNCATE не удалил устаревшую строку"

    counts = asyncio.run(_counts(transfer.sqlite))
    assert counts["settings"][0] == counts["settings"][1], "settings после TRUNCATE не сошлись"
    assert counts["chats"] == transfer.counts["chats"], "--truncate задел чужие таблицы"


# ---------------------------------------------------------------------------
# Чистые хелперы: конвертация значений, SQL, маскирование DSN
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, False),
        (1, True),
        (2, True),
        ("0", False),
        ("1", True),
        ("true", True),
        ("FALSE", False),
        ("off", False),
        ("", False),
        (None, None),
        (True, True),
    ],
)
def test_to_bool_converts_sqlite_scalars(raw: Any, expected: bool | None) -> None:
    """0/1, строки и NULL превращаются в ``bool``/``None``."""
    assert migrate_to_pg.to_bool(raw) is expected


def test_to_bool_rejects_garbage() -> None:
    """Непонятное значение — ошибка, а не тихое ``False``."""
    with pytest.raises(ValueError):
        migrate_to_pg.to_bool("может быть")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (1_700_000_000, 1_700_000_000),
        (1_700_000_000.6, 1_700_000_001),
        (1_700_000_000.4, 1_700_000_000),
        ("1700000000", 1_700_000_000),
        ("1700000000.9", 1_700_000_000),
        ("2023-11-14T22:13:20+00:00", 1_700_000_000),
        (None, None),
        ("", None),
    ],
)
def test_to_epoch_normalizes_to_int(raw: Any, expected: int | None) -> None:
    """unix-секунды приводятся к ``int`` (в PG это BIGINT, не timestamptz)."""
    result = migrate_to_pg.to_epoch(raw)
    assert result == expected
    assert result is None or isinstance(result, int)


def test_to_json_text_keeps_structure_and_defaults() -> None:
    """TEXT/JSON → компактный JSON-текст; NULL получает default для NOT NULL."""
    assert json.loads(migrate_to_pg.to_json_text('{"b": 1, "a": 2}')) == {"b": 1, "a": 2}
    assert json.loads(migrate_to_pg.to_json_text("[1, 2, 3]")) == [1, 2, 3]
    assert migrate_to_pg.to_json_text(None) is None
    assert migrate_to_pg.to_json_text(None, "{}") == "{}"
    assert migrate_to_pg.to_json_text("", "[]") == "[]"
    # Невалидный JSON не роняет перенос: строка остаётся JSON-строкой.
    assert json.loads(migrate_to_pg.to_json_text("не json")) == "не json"
    assert json.loads(migrate_to_pg.to_json_text(b'{"a": 1}')) == {"a": 1}


def test_canonical_value_matches_sqlite_and_pg_forms() -> None:
    """Дайджест не зависит от того, как значение выглядит в SQLite и в PG."""
    assert migrate_to_pg.canonical_value(1, migrate_to_pg.KIND_BOOL) == "1"
    assert migrate_to_pg.canonical_value(True, migrate_to_pg.KIND_BOOL) == "1"
    assert migrate_to_pg.canonical_value(0, migrate_to_pg.KIND_BOOL) == "0"
    assert migrate_to_pg.canonical_value(False, migrate_to_pg.KIND_BOOL) == "0"
    # JSONB в PG не хранит порядок ключей — канонизация сортирует их.
    assert (
        migrate_to_pg.canonical_value('{"b": 2, "a": 1}', migrate_to_pg.KIND_JSON)
        == '{"a":1,"b":2}'
    )
    assert migrate_to_pg.canonical_value(1.0, migrate_to_pg.KIND_NUM) == "1"
    assert migrate_to_pg.canonical_value(None, migrate_to_pg.KIND_TEXT) == "\x00"


def test_chunks_split_without_loss() -> None:
    """Нарезка на чанки не теряет и не дублирует элементы."""
    parts = list(migrate_to_pg.chunks(list(range(7)), 3))
    assert [len(part) for part in parts] == [3, 3, 1]
    assert [item for part in parts for item in part] == list(range(7))
    assert list(migrate_to_pg.chunks([], 3)) == []


def test_keyset_where_single_and_composite() -> None:
    """Keyset-условие для одного и составного PK."""
    assert migrate_to_pg.keyset_where(("id",), lambda i: f"${i}") == '"id" > $1'
    assert (
        migrate_to_pg.keyset_where(("chat_id", "user_id"), lambda i: f"${i}")
        == '("chat_id", "user_id") > ($1, $2)'
    )


def test_plan_columns_applies_renames_and_skips_unknown() -> None:
    """``findings_json`` → ``findings``; лишние колонки источника отбрасываются."""
    spec = migrate_to_pg.SPECS["events"]
    plan = migrate_to_pg.plan_columns(
        spec,
        ["id", "chat_id", "findings_json", "нет_такой_колонки"],
        ["id", "chat_id", "findings"],
    )
    assert [(col.source, col.target) for col in plan] == [
        ("id", "id"),
        ("chat_id", "chat_id"),
        ("findings_json", "findings"),
    ]
    assert plan[2].kind == migrate_to_pg.KIND_JSON

    with pytest.raises(ValueError, match="ключевых"):
        migrate_to_pg.plan_columns(spec, ["chat_id", "findings_json"], ["chat_id", "findings"])


def test_pg_select_collates_only_text_keys() -> None:
    """Регрессия: ``COLLATE "C"`` не ставится числовым PK (PG это запрещает)."""
    text_spec = migrate_to_pg.SPECS["portal_sessions"]
    text_plan = (migrate_to_pg.ColumnMap("token", "token"),)
    text_sql = migrate_to_pg.pg_select(text_spec, text_plan, 1, frozenset({"token"}))
    assert 'ORDER BY "token" COLLATE "C"' in text_sql

    int_spec = migrate_to_pg.SPECS["chats"]
    int_plan = (migrate_to_pg.ColumnMap("chat_id", "chat_id"),)
    int_sql = migrate_to_pg.pg_select(int_spec, int_plan, 1, frozenset())
    assert "COLLATE" not in int_sql, int_sql
    assert 'ORDER BY "chat_id"' in int_sql

    # Текстовый ключ без пометки collatable тоже обходится без COLLATE.
    plain_sql = migrate_to_pg.pg_select(text_spec, text_plan, 1, frozenset())
    assert "COLLATE" not in plain_sql


def test_mask_dsn_hides_password_only() -> None:
    """В логах пароль скрыт, остальное читаемо; DSN без пароля не меняется."""
    masked = migrate_to_pg._mask_dsn("postgresql://postgres:secret@127.0.0.1:55432/shield")
    assert masked == "postgresql://postgres:***@127.0.0.1:55432/shield"
    assert "secret" not in masked
    assert migrate_to_pg._mask_dsn("postgresql://postgres@127.0.0.1:55432/shield") == (
        "postgresql://postgres@127.0.0.1:55432/shield"
    )


# ---------------------------------------------------------------------------
# CLI: коды возврата и валидация аргументов (без подключения к PG)
# ---------------------------------------------------------------------------


def test_unknown_table_is_rejected(tmp_path: Path) -> None:
    """Неизвестное имя в ``--tables`` — ``SystemExit`` с подсказкой."""
    sqlite_path = tmp_path / "bot.db"
    sqlite_path.write_bytes(b"")
    with pytest.raises(SystemExit) as excinfo:
        migrate_to_pg.main(
            ["--sqlite", str(sqlite_path), "--dsn", "postgresql://u@h/db", "--tables", "nope"]
        )
    assert "nope" in str(excinfo.value)


def test_missing_dsn_returns_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Без DSN мигратор не идёт в сеть и возвращает 1."""
    monkeypatch.delenv("SHIELD_PG_DSN", raising=False)
    sqlite_path = tmp_path / "bot.db"
    sqlite_path.write_bytes(b"")
    assert migrate_to_pg.main(["--sqlite", str(sqlite_path), "--quiet"]) == 1


def test_non_positive_batch_returns_one(tmp_path: Path) -> None:
    """``--batch 0`` отсекается до подключения к PG."""
    sqlite_path = tmp_path / "bot.db"
    sqlite_path.write_bytes(b"")
    code = migrate_to_pg.main(
        ["--sqlite", str(sqlite_path), "--dsn", "postgresql://u@h/db", "--batch", "0", "--quiet"]
    )
    assert code == 1


def test_missing_sqlite_file_returns_one(tmp_path: Path) -> None:
    """Несуществующий путь к SQLite — код 1, без трейсбека."""
    missing = tmp_path / "нет-такой-базы.db"
    code = migrate_to_pg.main(["--sqlite", str(missing), "--dsn", "postgresql://u@h/db", "--quiet"])
    assert code == 1
