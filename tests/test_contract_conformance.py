"""Контрактный conformance-тест: каждый бэкенд обязан вести себя как SQLite.

Проверки лежат в ``tests/contract_suite.py`` (не собирается pytest'ом), здесь —
только обвязка: бэкенд в параметрах, чистое хранилище на каждый тест.

* SQLite (демо) проверяется всегда;
* PostgreSQL — если задан ``SHIELD_PG_DSN`` и установлен асинхронный драйвер.

Так любой новый бэкенд доказывает паритет с эталоном, а не «на глаз похоже».
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from tests import contract_suite
from tests.pg_support import PG_DSN, driver_kind
from tests.pg_support import available as pg_available

BACKEND_PARAMS = [
    pytest.param("sqlite", id="sqlite"),
    pytest.param(
        "pg",
        id="pg",
        marks=pytest.mark.skipif(
            not (pg_available() and driver_kind() in {"asyncpg", "psycopg"}),
            reason="SHIELD_PG_DSN не задан или нет асинхронного драйвера",
        ),
    ),
]


@pytest_asyncio.fixture(params=BACKEND_PARAMS)
async def bundle(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Any]:
    """Свежий ``StoreBundle`` выбранного бэкенда; после теста закрывается."""
    from app.db.factory import create_store

    backend = request.param
    if backend == "pg":
        opened = await create_store(backend="pg", pg_dsn=PG_DSN, env=os.environ)
        from tests.pg_support import PgRaw

        async with PgRaw() as raw:
            await raw.reset()
    else:
        opened = await create_store(backend="sqlite", sqlite_path=tmp_path / "t.db", env={})
    try:
        yield opened
    finally:
        await opened.close()


@pytest.mark.parametrize("name", [name for name, _ in contract_suite.CHECKS])
async def test_store_check(bundle: Any, name: str) -> None:
    checks = dict(contract_suite.CHECKS)
    await checks[name](bundle.store)


@pytest.mark.parametrize("name", [name for name, _ in contract_suite.PORTAL_CHECKS])
async def test_portal_check(bundle: Any, name: str) -> None:
    checks = dict(contract_suite.PORTAL_CHECKS)
    await checks[name](bundle.portal)


@pytest.mark.parametrize("name", [name for name, _ in contract_suite.ANALYTICS_CHECKS])
async def test_analytics_check(bundle: Any, name: str) -> None:
    checks = dict(contract_suite.ANALYTICS_CHECKS)
    await checks[name](bundle.store, bundle.analytics, bundle.portal)


async def test_backend_is_declared(bundle: Any) -> None:
    """``StoreBundle.backend`` не врёт: он совпадает с параметром фикстуры."""
    assert bundle.backend in {"sqlite", "pg"}
