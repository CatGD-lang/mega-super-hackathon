"""Общие фикстуры: временная БД с применённой схемой."""

from __future__ import annotations

from collections.abc import AsyncIterator

import aiosqlite
import pytest_asyncio

from app.db.database import connect, init_db


@pytest_asyncio.fixture
async def db(tmp_path) -> AsyncIterator[aiosqlite.Connection]:
    conn = await connect(tmp_path / "test.db")
    await init_db(conn)
    try:
        yield conn
    finally:
        await conn.close()
