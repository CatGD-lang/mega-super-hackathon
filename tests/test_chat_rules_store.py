"""SQLite-хранилище правил чата и паритет с PostgreSQL (``chat_rules``)."""

from __future__ import annotations

import aiosqlite
import pytest

from app.services.chat_rules import (
    RULES_MAX_LENGTH,
    RulesRepository,
    SqliteRulesStore,
    normalize_text,
)
from tests import pg_support

CHAT_ID = -1001
NOW = 1_800_000_000


def test_normalize_text_contract() -> None:
    assert normalize_text("  a \n b  ") == "a \n b"
    with pytest.raises(ValueError):
        normalize_text("   ")
    with pytest.raises(ValueError):
        normalize_text("x" * (RULES_MAX_LENGTH + 1))
    assert normalize_text("x" * RULES_MAX_LENGTH) == "x" * RULES_MAX_LENGTH


async def test_sqlite_get_set_clear_and_repository_compat(db: aiosqlite.Connection) -> None:
    repo = RulesRepository(db)
    assert await repo.get(CHAT_ID) is None

    await repo.set(CHAT_ID, "  первое\nправило  ", updated_by=7, now=NOW)
    assert await repo.get(CHAT_ID) == "первое\nправило"

    async with db.execute(
        "SELECT chat_id, text, updated_by, updated_at FROM chat_rules WHERE chat_id = ?",
        (CHAT_ID,),
    ) as cur:
        row = await cur.fetchone()
    assert tuple(row) == (CHAT_ID, "первое\nправило", 7, NOW)

    await repo.set(CHAT_ID, "второе", now=NOW + 1)
    assert await repo.get(CHAT_ID) == "второе"

    assert await repo.clear(CHAT_ID) is True
    assert await repo.clear(CHAT_ID) is False
    assert await repo.get(CHAT_ID) is None


async def test_sqlite_validation_leaves_no_row(db: aiosqlite.Connection) -> None:
    store = SqliteRulesStore(db)
    for bad in ("   ", "x" * (RULES_MAX_LENGTH + 1)):
        with pytest.raises(ValueError):
            await store.set(CHAT_ID, bad)
    async with db.execute("SELECT COUNT(*) FROM chat_rules") as cur:
        assert (await cur.fetchone())[0] == 0


@pytest.mark.skipif(not pg_support.available(), reason="SHIELD_PG_DSN is not set")
async def test_pg_parity_with_sqlite(db: aiosqlite.Connection) -> None:
    if pg_support.driver_kind() != "asyncpg":
        pytest.skip("asyncpg is required for PgChatRulesStore parity")

    import asyncpg

    from app.db.pg.chat_rules import PgChatRulesStore

    conn = await asyncpg.connect(pg_support.PG_DSN)
    try:
        await conn.execute("TRUNCATE chat_rules RESTART IDENTITY CASCADE")
        stores = (SqliteRulesStore(db), PgChatRulesStore(conn))
        for store in stores:
            assert await store.get(CHAT_ID) is None
            await store.set(CHAT_ID, "  a \n b  ", updated_by=7, now=NOW)
            assert await store.get(CHAT_ID) == "a \n b"
            await store.set(CHAT_ID, "new", now=NOW + 1)
            assert await store.get(CHAT_ID) == "new"
            assert await store.clear(CHAT_ID) is True
            assert await store.clear(CHAT_ID) is False
            assert await store.get(CHAT_ID) is None
            with pytest.raises(ValueError):
                await store.set(CHAT_ID, "   ")
            with pytest.raises(ValueError):
                await store.set(CHAT_ID, "x" * (RULES_MAX_LENGTH + 1))

        pg = stores[1]
        await pg.set(CHAT_ID, "pg", updated_by=9, now=NOW)
        row = await conn.fetchrow(
            "SELECT chat_id, text, updated_by, updated_at FROM chat_rules WHERE chat_id = $1",
            CHAT_ID,
        )
        assert (row["chat_id"], row["text"], row["updated_by"], row["updated_at"]) == (
            CHAT_ID,
            "pg",
            9,
            NOW,
        )
        assert await RulesRepository(pg).get(CHAT_ID) == "pg"
    finally:
        await conn.close()
