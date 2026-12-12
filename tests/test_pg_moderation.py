"""Тесты PG-реализации домена модерации (``app/db/pg/moderation.py``).

Как это устроено:

* без ``SHIELD_PG_DSN`` модуль целиком скипается — обычный прогон в main не
  требует живого Postgres;
* схема ``db/pg/schema.sql`` накатывается один раз за сессию (она идемпотентна),
  поэтому тесты не платят за DDL на каждом кейсе;
* на каждый тест — свежий пул ``asyncpg`` и вычищенные таблицы
  (``RESET_TABLES`` из ``tests/pg_support.py``): тесты независимы и не видят
  данных друг друга;
* поведенческие кейсы берутся из общего ``tests/contract_suite.py`` — того же
  набора, которым SQLite-эталон проверяется в ``test_contract_conformance.py``.
  Так паритет доказывается, а не «на глаз похоже»;
* ниже — дополнительные кейсы PG-специфики: перевод ошибок драйвера в
  контрактные, мягкое ``close()``, работа на одном соединении.

Запуск::

    $env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_a2"
    python -m pytest tests/test_pg_moderation.py -q
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.db.contract.errors import Conflict, Unavailable, ValidationFailed
from app.db.contract.protocol import Store
from app.db.pg.moderation import PgStore, _limit, _translate
from app.services import counters
from tests import contract_suite
from tests.pg_support import PG_DSN, PgRaw
from tests.pg_support import available as pg_available

pytestmark = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "pg" / "schema.sql"

#: Те же константы, что у contract_suite: детерминированное «сейчас».
NOW = contract_suite.NOW
CHAT = contract_suite.CHAT
USER = contract_suite.USER
OTHER = contract_suite.OTHER


# ------------------------------------------------------------- обвязка -----


async def _open(dsn: str, *, min_size: int = 1, max_size: int = 4) -> Any:
    """Пул с короткими таймаутами: диск медленный, но тесты не должны висеть."""
    import asyncpg

    return await asyncpg.create_pool(
        dsn, min_size=min_size, max_size=max_size, timeout=30, command_timeout=60
    )


async def _apply_schema() -> None:
    """Накатить ``db/pg/schema.sql`` (идемпотентно, множественные стейтменты)."""
    import asyncpg

    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn = await asyncpg.connect(PG_DSN, timeout=30)
    try:
        await asyncio.wait_for(conn.execute(sql), timeout=180)
    finally:
        await conn.close()


async def _reset() -> None:
    """Вычистить все таблицы приложения (хелпер из ``tests/pg_support.py``)."""
    async with PgRaw() as raw:
        await raw.reset()


@pytest.fixture(scope="session")
def pg_schema() -> Iterator[None]:
    """Схема накатывается один раз за сессию, в отдельном (не тестовом) цикле."""
    asyncio.run(_apply_schema())
    yield


@pytest_asyncio.fixture
async def pool(pg_schema: None) -> AsyncIterator[Any]:
    opened = await _open(PG_DSN)
    try:
        yield opened
    finally:
        await opened.close()


@pytest_asyncio.fixture
async def store(pool: Any) -> AsyncIterator[PgStore]:
    """Чистый ``PgStore`` на каждый тест: таблицы пусты до и после."""
    await _reset()
    try:
        yield PgStore(pool)
    finally:
        await _reset()


# ------------------------------------ поведенческий паритет с эталоном -----


@pytest.mark.parametrize("name", [name for name, _ in contract_suite.CHECKS])
async def test_contract_check(store: PgStore, name: str) -> None:
    """Каждый кейс общего набора обязан пройти на PostgreSQL."""
    await dict(contract_suite.CHECKS)[name](store)


async def test_store_matches_protocol(store: PgStore) -> None:
    """Структурно это ``Store`` из контракта (фасеты + ping/close)."""
    assert isinstance(store, Store)


async def test_ping_and_close(store: PgStore) -> None:
    assert await store.ping() is True
    await store.close()
    # close() мягкий: пулом владеет оркестратор, стор остаётся живым.
    assert await store.ping() is True


# --------------------------------------- тонкости эталона, важные отдельно --


async def test_chat_update_without_fields_returns_chat(store: PgStore) -> None:
    """``update`` без полей не делает UPDATE, но возвращает текущее состояние."""
    await store.chats.get_or_create(CHAT, title="T", now=NOW)
    chat = await store.chats.update(CHAT, now=NOW + 5)
    assert chat is not None
    assert chat.title == "T"
    assert chat.updated_at == NOW


async def test_chat_update_unknown_field_raises(store: PgStore) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    with pytest.raises(ValueError):
        await store.chats.update(CHAT, bogus_field=1)


async def test_seen_users_username_none_erases(store: PgStore) -> None:
    """``username=None`` затирает прошлый ник: паритет с SQLite (перезапись)."""
    await store.seen_users.touch(CHAT, USER, username="Alice", now=NOW)
    await store.seen_users.touch(CHAT, USER, full_name="Alice A", now=NOW + 5)
    seen = await store.seen_users.get(CHAT, USER)
    assert seen is not None
    assert seen.username is None
    assert seen.full_name == "Alice A"
    assert await store.seen_users.find_by_username(CHAT, "alice") is None


async def test_seen_users_username_taken_over_by_another_user(store: PgStore) -> None:
    """Ник перешёл к другому человеку — у прежнего владельца он снимается."""
    await store.seen_users.touch(CHAT, USER, username="bob", now=NOW)
    await store.seen_users.touch(CHAT, OTHER, username="@Bob", now=NOW + 10)
    assert (await store.seen_users.get(CHAT, USER)).username is None
    found = await store.seen_users.find_by_username(CHAT, "@bob")
    assert found is not None
    assert found.user_id == OTHER


async def test_seen_users_lookup_rejects_empty_username(store: PgStore) -> None:
    await store.seen_users.touch(CHAT, USER, username="alice", now=NOW)
    assert await store.seen_users.find_by_username(CHAT, "@") is None
    assert await store.seen_users.find_by_username(CHAT, "") is None


async def test_filters_options_are_replaced_not_merged(store: PgStore) -> None:
    """``options_json`` перезаписывается целиком, ``None`` даёт ``{}``."""
    await store.chats.get_or_create(CHAT, now=NOW)
    await store.filters.upsert(CHAT, "links", options={"allow": ["x.com"], "deny": ["y.com"]})
    replaced = await store.filters.upsert(CHAT, "links", options={"deny": ["z.com"]})
    assert replaced.options == {"deny": ["z.com"]}
    cleared = await store.filters.upsert(CHAT, "links")
    assert cleared.options == {}


async def test_filters_reject_non_mapping_options(store: PgStore) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    with pytest.raises(TypeError):
        await store.filters.upsert(CHAT, "links", options=["not", "a", "mapping"])  # type: ignore[arg-type]


async def test_events_findings_roundtrip_keeps_json(store: PgStore) -> None:
    """JSONB отдаётся наружу строкой ``findings_json`` -> тот же список словарей."""
    findings = [{"rule": "links", "score": 80}, {"rule": "spam", "score": 10}]
    event_id = await store.events.add(CHAT, verdict="review", findings=findings, now=NOW)
    event = await store.events.get(event_id)
    assert event is not None
    assert event.findings == findings


async def test_events_add_rolls_back_insert_and_counter_on_failure(
    store: PgStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    bump = counters.bump

    async def bump_then_fail(*args: Any, **kwargs: Any) -> None:
        await bump(*args, **kwargs)
        raise RuntimeError("counter write failed")

    monkeypatch.setattr(counters, "bump", bump_then_fail)
    with pytest.raises(RuntimeError, match="counter write failed"):
        await store.events.add(CHAT, verdict="block", now=NOW)

    assert await store.events.recent(chat_id=CHAT) == []
    assert await counters.read_counters(store.pool, CHAT) is None


async def test_concurrent_events_add_same_chat_keeps_all_increments(store: PgStore) -> None:
    cases = [
        ("allow", "none"),
        ("block", "warn+ban"),
        ("review", "none"),
        ("review", "manual:allow"),
    ]
    ids = await asyncio.gather(
        *(
            store.events.add(CHAT, verdict=verdict, action=action, now=NOW + i)
            for i, (verdict, action) in enumerate(cases * 8)
        )
    )
    # Запись задним числом не должна уменьшать last_event_at.
    ids.append(await store.events.add(CHAT, verdict="allow", now=NOW - 1))

    assert len(set(ids)) == 33
    assert len(await store.events.recent(chat_id=CHAT)) == 33
    assert await counters.read_counters(store.pool, CHAT) == {
        "chat_id": CHAT,
        "org_id": None,
        "events_total": 33,
        "blocks_total": 8,
        "reviews_open": 8,
        "warnings_active": 8,
        "punishments_active": 8,
        "members_seen": 0,
        "staff_count": 0,
        "last_event_at": NOW + 31,
        "updated_at": NOW - 1,
    }


async def test_input_validation_matches_reference(store: PgStore) -> None:
    """``ValueError`` на входных данных — как в SQLite-эталоне, до похода в БД."""
    with pytest.raises(ValueError):
        await store.events.add(CHAT, verdict="maybe", now=NOW)
    with pytest.raises(ValueError):
        await store.events.add(CHAT, verdict="block", score=101, now=NOW)
    with pytest.raises(ValueError):
        await store.warnings.add(CHAT, USER, ttl_seconds=0, now=NOW)
    with pytest.raises(ValueError):
        await store.punishments.add(CHAT, USER, "slap", source="manual", now=NOW)
    with pytest.raises(ValueError):
        await store.punishments.add(CHAT, USER, "mute", source="skynet", now=NOW)


async def test_limits_are_clamped_like_reference(store: PgStore) -> None:
    """``_limit`` эталона: 1..500, поэтому limit=0 всё равно отдаёт одну запись."""
    await store.events.add(CHAT, verdict="allow", now=NOW)
    await store.events.add(CHAT, verdict="block", now=NOW + 1)
    assert _limit(0) == 1
    assert _limit(10_000) == 500
    assert len(await store.events.recent(limit=0)) == 1


# -------------------------------------- PG-специфика: ошибки и соединения ---


async def test_single_connection_mode(pool: Any) -> None:
    """Конструктор принимает и одно соединение (удобно для скриптов/тестов)."""
    import asyncpg

    conn = await asyncpg.connect(PG_DSN, timeout=30)
    try:
        local = PgStore(conn)
        assert await local.ping() is True
        await local.settings.set("k", "v", now=NOW)
        assert await local.settings.get("k") == "v"
        chat = await local.chats.get_or_create(CHAT, now=NOW)
        assert chat.chat_id == CHAT
    finally:
        await conn.close()


async def test_ping_is_false_when_pool_is_gone(pool: Any) -> None:
    local = PgStore(pool)
    assert await local.ping() is True
    await pool.close()
    assert await local.ping() is False


async def test_dead_pool_translates_to_unavailable(pool: Any) -> None:
    """Ошибки соединения драйвера наружу выходят как ``Unavailable``."""
    local = PgStore(pool)
    await pool.close()
    with pytest.raises(Unavailable):
        await local.settings.get("key")


async def test_foreign_key_violation_translates_to_conflict(store: PgStore) -> None:
    """Белый список ссылается на чат: чужой chat_id -> ``Conflict``, а не краш."""
    with pytest.raises(Conflict):
        await store.whitelist.add(CHAT, USER, now=NOW)


async def test_check_violation_translates_to_validation_failed(store: PgStore) -> None:
    """CHECK-ограничение схемы -> ``ValidationFailed``."""
    await store.chats.get_or_create(CHAT, now=NOW)
    with pytest.raises(ValidationFailed):
        await store.chats.update(CHAT, mode="bogus", now=NOW)


def test_translate_keeps_unknown_driver_errors() -> None:
    """Незнакомые ошибки драйвера не маскируются под контрактные."""
    import asyncpg

    assert isinstance(_translate(asyncpg.UniqueViolationError("dup")), Conflict)
    assert isinstance(_translate(asyncpg.PostgresConnectionError("down")), Unavailable)
    assert isinstance(_translate(OSError("socket")), Unavailable)
    assert _translate(asyncpg.SyntaxOrAccessError("boom")) is None
