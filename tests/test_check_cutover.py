"""Тесты preflight-чека cutover: ``scripts/check_cutover.py`` (без сети и без PG).

Все проверки — на чистых функциях и фейковом пуле: реальный PostgreSQL и
внешние вызовы здесь не нужны, ``check_schema`` подменяется фейком.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_cutover  # noqa: E402

# ``ok|warn|fail|skip`` + имя чека + деталь: формат отчёта не должен «плыть».
LINE_RE = re.compile(r"^(ok|warn|fail|skip)\s+(\S+)\s+(\S.*)$")

SECRET = "SuperSecret"
GOOD_DSN = f"postgresql://shield:{SECRET}@db.internal:5432/shield"
GOOD_ENV = {
    "SHIELD_STORE": "pg",
    "SHIELD_PG_DSN": GOOD_DSN,
    "DATABASE_PATH": "data/bot.db",
}
SQLITE_ENV = {"SHIELD_STORE": "sqlite", "DATABASE_PATH": "data/bot.db"}


# --- фейковый пул asyncpg ---------------------------------------------------
class _FakeConn:
    """Соединение-заглушка: отдаёт заранее заданные значения."""

    def __init__(self, total: int, partitioned: int, rows: list[dict[str, str]]) -> None:
        self._values = [total, partitioned]
        self._rows = rows

    async def fetchval(self, _query: str, *_args: Any) -> int:
        return self._values.pop(0)

    async def fetch(self, _query: str, _args: Any) -> list[dict[str, str]]:
        return self._rows


class _FakeAcquire:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeConn:
        return self._conn

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self._conn)


class _BrokenPool:
    def acquire(self) -> Any:
        raise RuntimeError("нет сети")


def _rows(*names: str) -> list[dict[str, str]]:
    return [{"relname": name} for name in names]


def _fake_pool(
    total: int = 30, partitioned: int = 1, names: tuple[str, ...] | None = None
) -> _FakePool:
    keys = names if names is not None else check_cutover.REQUIRED_TABLES
    return _FakePool(_FakeConn(total, partitioned, _rows(*keys)))


def _check_lines(report: str) -> list[str]:
    return [
        line for line in report.splitlines() if line[:4].strip() in {"ok", "warn", "fail", "skip"}
    ]


# --- 1. main: коды возврата -------------------------------------------------
def test_ok_env_gives_exit_code_zero(capsys: pytest.CaptureFixture[str]) -> None:
    code = check_cutover.main(["--skip-db"], env=GOOD_ENV)
    out = capsys.readouterr().out
    assert code == 0
    assert "ИТОГ: можно переключать" in out


def test_missing_dsn_is_blocker(capsys: pytest.CaptureFixture[str]) -> None:
    code = check_cutover.main(["--skip-db"], env={"SHIELD_STORE": "pg"})
    out = capsys.readouterr().out
    assert code == 1
    assert f"fail {check_cutover.CHECK_DSN}" in out
    assert "SHIELD_PG_DSN" in out
    assert "ИТОГ: есть блокеры (1)" in out


def test_sqlite_env_without_dsn_is_not_blocker() -> None:
    code = check_cutover.main(["--skip-db"], env=SQLITE_ENV)
    assert code == 0


# --- 2. маскирование пароля -------------------------------------------------
def test_password_is_masked_in_report(capsys: pytest.CaptureFixture[str]) -> None:
    code = check_cutover.main(["--skip-db", "--json"], env=GOOD_ENV)
    payload = capsys.readouterr().out
    assert code == 0
    assert SECRET not in payload
    assert "shield:***@db.internal:5432/shield" in payload


def test_mask_dsn_unit() -> None:
    assert check_cutover.mask_dsn(GOOD_DSN) == "postgresql://shield:***@db.internal:5432/shield"
    assert check_cutover.mask_dsn("postgresql://db/shield") == "postgresql://db/shield"
    assert check_cutover.mask_dsn("redis://:p@127.0.0.1:6379/0") == "redis://:***@127.0.0.1:6379/0"
    assert check_cutover.mask_dsn("") == ""


def test_check_env_hides_password() -> None:
    details = " ".join(item.detail for item in check_cutover.check_env(GOOD_ENV))
    assert SECRET not in details


# --- 3. DSN -----------------------------------------------------------------
def test_invalid_dsn_is_fail() -> None:
    results = check_cutover.check_dsn("просто строка")
    assert results[0].check == check_cutover.CHECK_DSN_PARSE
    assert results[0].status == check_cutover.STATUS_FAIL
    assert results[1].status == check_cutover.STATUS_SKIP


def test_empty_dbname_is_fail() -> None:
    results = check_cutover.check_dsn("postgresql://user:pass@db.internal:5432/")
    assert results[0].status == check_cutover.STATUS_FAIL
    assert "dbname" in results[0].detail


def test_localhost_dsn_warns() -> None:
    results = check_cutover.check_dsn("postgresql://user:pass@localhost:5432/shield")
    assert results[0].status == check_cutover.STATUS_OK
    assert results[1].check == check_cutover.CHECK_DSN_HOST
    assert results[1].status == check_cutover.STATUS_WARN
    assert "localhost" in results[1].detail


def test_remote_dsn_parses_host_port_dbname() -> None:
    host, port, dbname = check_cutover.parse_dsn(GOOD_DSN)
    assert (host, port, dbname) == ("db.internal", 5432, "shield")


def test_dsn_flag_overrides_env(capsys: pytest.CaptureFixture[str]) -> None:
    env = {"SHIELD_STORE": "pg", "SHIELD_PG_DSN": "мусор"}
    code = check_cutover.main(["--skip-db", "--dsn", GOOD_DSN], env=env)
    assert code == 0
    assert SECRET not in capsys.readouterr().out


# --- 4. Redis и AI ----------------------------------------------------------
def test_redis_without_scheme_is_fail() -> None:
    result = check_cutover.check_redis({"SHIELD_REDIS_URL": "cache:6379"})
    assert result.status == check_cutover.STATUS_FAIL
    assert (
        check_cutover.main(["--skip-db"], env={**GOOD_ENV, "SHIELD_REDIS_URL": "cache:6379"}) == 1
    )


def test_redis_with_scheme_is_ok_and_empty_is_skip() -> None:
    assert (
        check_cutover.check_redis({"SHIELD_REDIS_URL": "redis://127.0.0.1:6379/0"}).status == "ok"
    )
    assert check_cutover.check_redis({}).status == check_cutover.STATUS_SKIP


def test_ai_enabled_without_budget_warns_not_blocks(capsys: pytest.CaptureFixture[str]) -> None:
    env = {**SQLITE_ENV, "AI_ENABLED": "true", "AI_BASE_URL": "http://llm.local/v1"}
    result = check_cutover.check_ai(env)
    assert result.status == check_cutover.STATUS_WARN
    assert "AI_MODEL_CHEAP/AI_MODEL_STRONG" in result.detail
    assert "AI_BUDGET_USD" in result.detail
    assert check_cutover.main(["--skip-db"], env=env) == 0
    assert "warn ai.config" in capsys.readouterr().out


def test_ai_disabled_by_default_is_ok() -> None:
    assert check_cutover.check_ai({}).status == check_cutover.STATUS_OK


# --- 5. формат отчёта и флаги ----------------------------------------------
async def test_report_lines_have_stable_format() -> None:
    results = await check_cutover.collect(GOOD_ENV, skip_db=True)
    lines = _check_lines(check_cutover.render_text(results))
    assert len(lines) == len(results)
    for line in lines:
        assert LINE_RE.match(line), line


async def test_report_contains_all_checks() -> None:
    results = await check_cutover.collect(GOOD_ENV, skip_db=True)
    names = [item.check for item in results]
    expected = {
        check_cutover.CHECK_STORE,
        check_cutover.CHECK_DSN,
        check_cutover.CHECK_REDIS,
        check_cutover.CHECK_AI,
        check_cutover.CHECK_DSN_PARSE,
        check_cutover.CHECK_DSN_HOST,
        check_cutover.CHECK_DATA,
        check_cutover.CHECK_SCHEMA,
    }
    assert expected <= set(names)
    assert set(names) <= set(check_cutover.ALL_CHECKS)


def test_json_output_contains_status_for_every_check(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert check_cutover.main(["--json", "--skip-db"], env=GOOD_ENV) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["blockers"] == 0
    assert payload["verdict"] == "можно переключать"
    assert payload["checks"]
    for item in payload["checks"]:
        assert item["status"] in {"ok", "warn", "fail", "skip"}
        assert item["check"] and item["detail"]


async def test_skip_db_does_not_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_dsn: str) -> Any:
        raise AssertionError("при --skip-db подключаться нельзя")

    monkeypatch.setattr(check_cutover, "_open_pool", _boom)
    results = await check_cutover.collect(GOOD_ENV, skip_db=True)
    schema = next(item for item in results if item.check == check_cutover.CHECK_SCHEMA)
    assert schema.status == check_cutover.STATUS_SKIP
    assert "--skip-db" in schema.detail


async def test_no_dsn_skips_schema_instead_of_crash() -> None:
    results = await check_cutover.collect(SQLITE_ENV, skip_db=False)
    schema = next(item for item in results if item.check == check_cutover.CHECK_SCHEMA)
    assert schema.status == check_cutover.STATUS_SKIP
    assert check_cutover.summarize(results)[0] == 0


# --- 6. check_schema на фейковом пуле ---------------------------------------
async def test_check_schema_ok_with_fake_pool() -> None:
    results = await check_cutover.check_schema(_fake_pool())
    assert [item.check for item in results] == [
        check_cutover.CHECK_SCHEMA,
        check_cutover.CHECK_PARTITIONS,
        check_cutover.CHECK_KEY_TABLES,
    ]
    assert all(item.status == check_cutover.STATUS_OK for item in results)


async def test_check_schema_too_few_tables_fails() -> None:
    results = await check_cutover.check_schema(_fake_pool(total=3))
    assert results[0].check == check_cutover.CHECK_SCHEMA
    assert results[0].status == check_cutover.STATUS_FAIL
    assert "schema.sql" in results[0].detail


async def test_check_schema_missing_partition_and_tables_fail() -> None:
    pool = _fake_pool(partitioned=0, names=("events", "stats_daily"))
    results = await check_cutover.check_schema(pool)
    by_name = {item.check: item for item in results}
    assert by_name[check_cutover.CHECK_PARTITIONS].status == check_cutover.STATUS_FAIL
    assert by_name[check_cutover.CHECK_KEY_TABLES].status == check_cutover.STATUS_FAIL
    assert "chat_counters" in by_name[check_cutover.CHECK_KEY_TABLES].detail


async def test_check_schema_connection_error_is_fail_not_raise() -> None:
    results = await check_cutover.check_schema(_BrokenPool())
    assert len(results) == 1
    assert results[0].status == check_cutover.STATUS_FAIL
    assert "нет подключения" in results[0].detail


# --- 7. источник данных SQLite ---------------------------------------------
def _make_sqlite(path: Path, chats: int, events: int, quarantine: int) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE chats (chat_id INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, action TEXT)")
        conn.executemany("INSERT INTO chats VALUES (?)", [(i,) for i in range(chats)])
        conn.executemany(
            "INSERT INTO events VALUES (?, ?)",
            [(i, "quarantine" if i < quarantine else "none") for i in range(events)],
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_check_data_counts_rows(tmp_path: Path) -> None:
    path = _make_sqlite(tmp_path / "bot.db", chats=2, events=5, quarantine=3)
    result = check_cutover.check_data(path)[0]
    assert result.status == check_cutover.STATUS_OK
    assert "chats=2" in result.detail
    assert "events=5" in result.detail
    assert "карантин=3" in result.detail


def test_check_data_missing_file_warns(tmp_path: Path) -> None:
    result = check_cutover.check_data(tmp_path / "нет.db")[0]
    assert result.status == check_cutover.STATUS_WARN
    assert "не найден" in result.detail


def test_check_data_without_path_is_skip() -> None:
    assert check_cutover.check_data(None)[0].status == check_cutover.STATUS_SKIP


def test_check_data_empty_source_warns(tmp_path: Path) -> None:
    path = _make_sqlite(tmp_path / "empty.db", chats=0, events=0, quarantine=0)
    result = check_cutover.check_data(path)[0]
    assert result.status == check_cutover.STATUS_WARN
    assert "переносить нечего" in result.detail


def test_unknown_store_value_warns() -> None:
    results = check_cutover.check_env(
        {"SHIELD_STORE": "mysql", "SHIELD_REDIS_URL": "redis://h:6379"}
    )
    store = next(item for item in results if item.check == check_cutover.CHECK_STORE)
    assert store.status == check_cutover.STATUS_WARN
