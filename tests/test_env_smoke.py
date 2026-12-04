"""Smoke-тесты окружения: проверяют версии и работу стека без запуска бота."""

import sys

import aiogram
import aiosqlite


def test_python_version() -> None:
    assert sys.version_info >= (3, 10)


def test_aiogram_is_v3() -> None:
    assert aiogram.__version__.startswith("3.")


async def test_aiosqlite_roundtrip(tmp_path) -> None:
    db_path = tmp_path / "smoke.db"
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("CREATE TABLE t (x INTEGER)")
        await conn.execute("INSERT INTO t (x) VALUES (?)", (42,))
        await conn.commit()
        async with conn.execute("SELECT x FROM t") as cursor:
            row = await cursor.fetchone()
    assert row == (42,)


def test_pytest_asyncio_available() -> None:
    import pytest_asyncio

    assert pytest_asyncio.__version__
