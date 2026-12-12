"""Пул соединений asyncpg — единственная точка входа в PostgreSQL.

Модуль отдаёт :func:`open_pool` (создать пул и проверить соединение) и
:func:`ping` (безопасная проверка живости). DSN принято брать из окружения
``SHIELD_PG_DSN``: ровно так его ждёт ``app/db/factory.py``.

    from app.db.pg import open_pool

    pool = await open_pool("postgresql://postgres@127.0.0.1:55432/shield")
    try:
        ...
    finally:
        await pool.close()
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import asyncpg

log = logging.getLogger(__name__)

#: Переменная окружения с DSN (см. app/db/factory.py).
ENV_DSN = "SHIELD_PG_DSN"
DEFAULT_MIN_SIZE = 1
DEFAULT_MAX_SIZE = 10
DEFAULT_COMMAND_TIMEOUT = 30.0
#: Сколько ждать установления соединения (asyncpg по умолчанию тоже 60 с,
#: но явный параметр нужен тестам/скриптам на медленном стенде).
DEFAULT_CONNECT_TIMEOUT = 60.0
#: Видно в ``pg_stat_activity`` — по нему легко отличить бота от psql.
DEFAULT_APPLICATION_NAME = "shield"


@dataclass(frozen=True, slots=True)
class PgPoolConfig:
    """Параметры пула; ``from_env`` читает ``SHIELD_PG_DSN``."""

    dsn: str
    min_size: int = DEFAULT_MIN_SIZE
    max_size: int = DEFAULT_MAX_SIZE
    command_timeout: float = DEFAULT_COMMAND_TIMEOUT

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PgPoolConfig:
        """Конфиг из окружения; ``ValueError``, если DSN не задан."""
        source = os.environ if env is None else env
        dsn = (source.get(ENV_DSN) or "").strip()
        if not dsn:
            raise ValueError(f"{ENV_DSN} не задан: не из чего строить пул PostgreSQL")
        return cls(dsn=dsn)


async def open_pool(
    dsn: str,
    *,
    min_size: int = DEFAULT_MIN_SIZE,
    max_size: int = DEFAULT_MAX_SIZE,
    command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
    timeout: float = DEFAULT_CONNECT_TIMEOUT,
    server_settings: dict[str, str] | None = None,
) -> asyncpg.Pool:
    """Создать пул и убедиться, что сервер отвечает на ``SELECT 1``.

    ``timeout`` ограничивает установление соединения: на медленном диске/стенде
    дефолт asyncpg (60 с) иногда мал, а на перегруженном сервере — наоборот,
    хочется падать раньше. Если проверка не прошла, пул закрывается и исключение
    уходит наверх — «полуоткрытых» пулов в приложении не остаётся.
    """
    settings = {"application_name": DEFAULT_APPLICATION_NAME}
    if server_settings:
        settings.update(server_settings)
    pool = await asyncpg.create_pool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        command_timeout=command_timeout,
        timeout=timeout,
        server_settings=settings,
    )
    try:
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except BaseException:
        await pool.close()
        raise
    log.debug("pg pool opened: min_size=%s max_size=%s", min_size, max_size)
    return pool


async def ping(pool: Any) -> bool:
    """True, если пул отвечает на ``SELECT 1``; никогда не бросает."""
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval("SELECT 1") == 1
    except Exception:  # noqa: BLE001 - health probe must not explode
        log.warning("pg ping failed", exc_info=True)
        return False


__all__ = [
    "DEFAULT_APPLICATION_NAME",
    "DEFAULT_COMMAND_TIMEOUT",
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_MAX_SIZE",
    "DEFAULT_MIN_SIZE",
    "ENV_DSN",
    "PgPoolConfig",
    "open_pool",
    "ping",
]
