"""``PgDedup``: один round-trip на апдейт, TTL и откат отметки.

Unit-часть работает на фейковом пуле: он записывает SQL и параметры и отдаёт
заранее заданные ответы, поэтому проверяется именно текст запроса и число
обращений к базе. PG-часть идёт на живой базе и скипается без ``SHIELD_PG_DSN``.

Чистка — ``DELETE`` по ``bot_id`` теста: ``TRUNCATE`` на этом инстансе занимает
минуты (см. ``tests/pg_support.py``).
"""

from __future__ import annotations

import asyncio
import os
import secrets
from typing import Any

import pytest

from app.transport.dedup import PgDedup

PG_DSN = (os.environ.get("SHIELD_PG_DSN") or "").strip()
pg_only = pytest.mark.skipif(not PG_DSN, reason="SHIELD_PG_DSN не задан")

BOT = 777

INSERT_PREFIX = "INSERT INTO update_dedup(bot_id, update_id, created_at)"
CONFLICT_UPSERT = "ON CONFLICT (bot_id, update_id) DO UPDATE SET created_at = EXCLUDED.created_at"
DELETE_SQL = "DELETE FROM update_dedup WHERE bot_id = $1 AND update_id = $2"


class FakePool:
    """Пул-заглушка: пишет вызовы и отдаёт заданные ответы по порядку."""

    def __init__(self, answers: list[Any] | None = None) -> None:
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.answers = list(answers or [])

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append(("fetchrow", " ".join(sql.split()), args))
        return self.answers.pop(0) if self.answers else None

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", " ".join(sql.split()), args))
        return "DELETE 1"


class BrokenPool:
    """Пул, который падает: ошибка обязана дойти наверх, а не потеряться."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def fetchrow(self, *_: Any, **__: Any) -> Any:
        raise self.exc

    async def execute(self, *_: Any, **__: Any) -> str:
        raise self.exc


# --- unit: фейковый пул -------------------------------------------------------


async def test_new_update_is_single_roundtrip() -> None:
    pool = FakePool([{"bot_id": BOT}])
    store = PgDedup(pool, clock=lambda: 1000.0)

    assert await store.check_and_mark(BOT, 5, ttl=60) is True

    assert len(pool.calls) == 1  # ровно один запрос, без DELETE перед INSERT
    kind, sql, args = pool.calls[0]
    assert kind == "fetchrow"
    assert sql.startswith(INSERT_PREFIX)
    assert CONFLICT_UPSERT in sql
    assert "WHERE update_dedup.created_at < EXCLUDED.created_at - $4" in sql
    assert sql.endswith("RETURNING bot_id")
    assert args == (BOT, 5, 1000, 60)


async def test_duplicate_inside_ttl_returns_false() -> None:
    pool = FakePool([None])  # ON CONFLICT ... WHERE не сработал -> строки нет
    store = PgDedup(pool, clock=lambda: 1000.0)

    assert await store.check_and_mark(BOT, 5, ttl=60) is False
    assert len(pool.calls) == 1


async def test_ttl_zero_keeps_memory_off() -> None:
    pool = FakePool([{"bot_id": BOT}])
    store = PgDedup(pool, clock=lambda: 1000.0)

    assert await store.check_and_mark(BOT, 5, ttl=0) is True

    _kind, sql, args = pool.calls[0]
    assert CONFLICT_UPSERT in sql
    assert "WHERE" not in sql  # безусловная перезапись отметки
    assert "$4" not in sql
    assert args == (BOT, 5, 1000)


async def test_explicit_now_overrides_clock() -> None:
    pool = FakePool([None])
    store = PgDedup(pool, clock=lambda: 1.0)

    await store.check_and_mark(BOT, 5, ttl=60, now=1234.5)
    assert pool.calls[0][2][2] == 1234


async def test_unmark_deletes_row() -> None:
    pool = FakePool()
    store = PgDedup(pool)

    await store.unmark(BOT, 5)

    assert pool.calls == [("execute", DELETE_SQL, (BOT, 5))]


async def test_pg_errors_are_wrapped_with_context() -> None:
    store = PgDedup(BrokenPool(OSError("соединение потеряно")))

    with pytest.raises(RuntimeError) as caught:
        await store.check_and_mark(BOT, 5, ttl=60)
    assert "update_dedup" in str(caught.value)
    assert "OSError" in str(caught.value)
    assert isinstance(caught.value.__cause__, OSError)  # ошибка не проглочена

    with pytest.raises(RuntimeError):
        await store.unmark(BOT, 5)


# --- PG: живая база -----------------------------------------------------------


@pytest.fixture
async def pg_pool() -> Any:
    """Пул на ``SHIELD_PG_DSN`` и уникальный ``bot_id`` под один тест."""
    from app.db.pg.pool import open_pool

    pool = await open_pool(PG_DSN, min_size=1, max_size=4)
    bot = secrets.randbelow(1_000_000) + 10_000
    try:
        yield pool, bot
    finally:
        await pool.execute("DELETE FROM update_dedup WHERE bot_id = $1", bot)
        await pool.close()


@pg_only
async def test_pg_new_then_duplicate(pg_pool: Any) -> None:
    pool, bot = pg_pool
    store = PgDedup(pool)

    assert await store.check_and_mark(bot, 1, ttl=3600) is True
    assert await store.check_and_mark(bot, 1, ttl=3600) is False


@pg_only
async def test_pg_ttl_expiry_reopens_update(pg_pool: Any) -> None:
    pool, bot = pg_pool
    store = PgDedup(pool)

    assert await store.check_and_mark(bot, 7, ttl=10, now=1000.0) is True
    # Внутри TTL — дубликат, отметка не перезаписывается.
    assert await store.check_and_mark(bot, 7, ttl=10, now=1005.0) is False
    # Отметка старше TTL — апдейт снова новый.
    assert await store.check_and_mark(bot, 7, ttl=10, now=1011.0) is True
    assert await store.check_and_mark(bot, 7, ttl=10, now=1012.0) is False


@pg_only
async def test_pg_unmark_allows_retry(pg_pool: Any) -> None:
    pool, bot = pg_pool
    store = PgDedup(pool)

    assert await store.check_and_mark(bot, 9, ttl=3600) is True
    await store.unmark(bot, 9)
    assert await store.check_and_mark(bot, 9, ttl=3600) is True


@pg_only
async def test_pg_ttl_zero_always_new(pg_pool: Any) -> None:
    pool, bot = pg_pool
    store = PgDedup(pool)

    assert await store.check_and_mark(bot, 11, ttl=0) is True
    assert await store.check_and_mark(bot, 11, ttl=0) is True


@pg_only
async def test_pg_concurrent_same_update_has_one_winner(pg_pool: Any) -> None:
    pool, bot = pg_pool
    store = PgDedup(pool)

    results = await asyncio.gather(*(store.check_and_mark(bot, 42, ttl=3600) for _ in range(20)))

    assert results.count(True) == 1
    assert results.count(False) == 19
