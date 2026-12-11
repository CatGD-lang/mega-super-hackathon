"""Общие фикстуры: временная БД с применённой схемой и store-контракт."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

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


@pytest_asyncio.fixture
async def store(tmp_path) -> AsyncIterator[Any]:
    """SQLite-хранилище как ``Store`` из контракта (демо-бэкенд).

    Новый код должен брать данные отсюда, а не из ``aiosqlite`` напрямую:
    так он одинаково работает и на PostgreSQL (``SHIELD_STORE=pg``).
    """
    from app.db.factory import open_sqlite

    bundle = await open_sqlite(tmp_path / "store.db")
    try:
        yield bundle.store
    finally:
        await bundle.close()


@pytest_asyncio.fixture
async def bundle(tmp_path) -> AsyncIterator[Any]:
    """Полный ``StoreBundle`` (store + portal + analytics) на SQLite."""
    from app.db.factory import open_sqlite

    opened = await open_sqlite(tmp_path / "bundle.db")
    try:
        yield opened
    finally:
        await opened.close()
