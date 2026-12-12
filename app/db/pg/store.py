"""Сборка PG-бандла: один пул на три фасета контракта.

``app/db/factory.py`` вызывает отсюда :func:`open_pg_bundle`; всё остальное
(``web/app.py``, ``app/bot.py``) работает уже с :class:`~app.db.factory.StoreBundle`
и не знает, что внутри PostgreSQL.

Порядок действий ровно один и он важен:

1. открыть пул (``open_pool`` проверяет ``SELECT 1`` — «полуоткрытых» пулов нет);
2. накатить схему и партиции (``migrate(pool=...)`` под advisory lock, идемпотентно);
3. собрать ``PgStore`` / ``PgPortalStore`` / ``PgAnalyticsStore`` на этом пуле.

Пул принадлежит бандлу: :meth:`PgStoreBundle.close` закрывает его один раз и
без исключений, повторный ``close``/``ping`` после закрытия не падает.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.db.contract.errors import Unavailable
from app.db.factory import StoreBundle
from app.db.pg.analytics import PgAnalyticsStore
from app.db.pg.migrate import migrate
from app.db.pg.moderation import PgStore
from app.db.pg.pool import open_pool, ping
from app.db.pg.portal import PgPortalStore

__all__ = ["PgStoreBundle", "open_pg_bundle"]


@dataclass(frozen=True, slots=True)
class PgStoreBundle(StoreBundle):
    """``StoreBundle`` с владением пулом: ``close()`` гасит соединения."""

    pool: Any = None

    async def ping(self) -> bool:
        """True, если пул отвечает; после ``close()`` — False, без исключений."""
        pool = self.pool
        if pool is None:
            return False
        try:
            if getattr(pool, "is_closing", None) and pool.is_closing():
                return False
        except Exception:  # noqa: BLE001 - проба живости не имеет права падать
            return False
        return bool(await ping(pool))

    async def close(self) -> None:
        """Закрыть пул (идемпотентно), затем — мягкое закрытие фасетов."""
        pool = self.pool
        if pool is not None:
            close = getattr(pool, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001 - уже закрыт/закрывается
                    pass
        await super().close()


async def open_pg_bundle(
    dsn: str,
    *,
    pool_size: int = 10,
    min_size: int = 1,
    command_timeout: float | None = None,
    run_migrations: bool = True,
) -> PgStoreBundle:
    """Открыть PG-бандл: пул → миграции → три фасета контракта.

    ``dsn`` — ``postgresql://user@host:port/db`` (asyncpg). Недоступный сервер,
    битый DSN и таймаут подключения переводятся в :class:`Unavailable`, чтобы
    вызывающий код мог уйти в degraded, а не упасть на старте.
    """
    target = (dsn or "").strip()
    if not target:
        raise Unavailable("пустой DSN: нельзя открыть PostgreSQL")

    kwargs: dict[str, Any] = {"min_size": min_size, "max_size": max(1, int(pool_size))}
    if command_timeout is not None:
        kwargs["command_timeout"] = float(command_timeout)

    try:
        pool = await open_pool(target, **kwargs)
    except Exception as exc:  # noqa: BLE001 - драйвер бросает что угодно
        raise Unavailable(f"PostgreSQL недоступен ({type(exc).__name__}): {exc}") from exc

    try:
        if run_migrations:
            try:
                await migrate(pool=pool)
            except Unavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - DDL может упасть чем угодно
                # Таймаут DDL (``command_timeout``), гонка двух миграторов,
                # битая схема — всё это «база сейчас не готова», а не баг кода:
                # наружу отдаём ``Unavailable``, чтобы фабрика ушла в degraded.
                raise Unavailable(
                    f"миграции PostgreSQL не применились ({type(exc).__name__}): {exc}"
                ) from exc
        store = PgStore(pool)
        portal = PgPortalStore(pool)
        analytics = PgAnalyticsStore(pool)
    except BaseException:
        await pool.close()
        raise

    return PgStoreBundle(
        backend="pg",
        store=store,
        portal=portal,
        analytics=analytics,
        pool=pool,
    )
