"""Store factory: one env variable switches the whole data layer.

    SHIELD_STORE=sqlite   -> data/bot.db (demo, default, nothing to install)
    SHIELD_STORE=pg       -> PostgreSQL (production), DSN in SHIELD_PG_DSN

Nothing else in the code base should branch on the backend: handlers get a
``Store``, the web layer gets ``PortalStore``/``AnalyticsStore`` from the
bundle below. Rolling back to the demo is one env change, which is exactly what
the cutover plan relies on.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.db.backend import BACKENDS, ENV_STORE, parse_backend
from app.db.contract.errors import Unavailable
from app.db.contract.protocol import AnalyticsStore, PortalStore, Store

DEFAULT_SQLITE_PATH = Path("data/bot.db")


@dataclass(frozen=True, slots=True)
class StoreBundle:
    """All three store facets plus lifecycle hooks, on one backend."""

    backend: str
    store: Store
    portal: PortalStore
    analytics: AnalyticsStore

    async def ping(self) -> bool:
        """True when the backend answers; never raises."""
        try:
            return bool(await self.store.ping())
        except Exception:  # noqa: BLE001 - health probe must not explode
            return False

    async def close(self) -> None:
        """Close the underlying connection/client; idempotent."""
        store = self.store
        close = getattr(store, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 - already closed is fine
                pass


def backend_from_env(env: Mapping[str, str] | None = None) -> str:
    """Resolve the backend, rejecting unexpected non-empty values."""
    return parse_backend(env)


def resolve_backend(backend: str | None, env: Mapping[str, str] | None = None) -> str:
    """Validate an explicit override or resolve the environment default."""
    return parse_backend(env if backend is None else {ENV_STORE: backend})


async def open_sqlite(
    path: Path | str = DEFAULT_SQLITE_PATH, *, migrate: bool = True
) -> StoreBundle:
    """Open the demo SQLite store and (by default) apply pending migrations."""
    from app.db import database
    from app.db.sqlite_store import SqliteAnalyticsStore, SqlitePortalStore, SqliteStore

    conn = await database.connect(path)
    if migrate:
        await database.init_db(conn)
    return StoreBundle(
        backend="sqlite",
        store=SqliteStore(conn),
        portal=SqlitePortalStore(conn),
        analytics=SqliteAnalyticsStore(conn),
    )


async def open_pg(dsn: str, *, pool_size: int = 10) -> StoreBundle:
    """Open the PostgreSQL store. Implemented by ``app/db/pg`` (A1/A2/A3/A4)."""
    try:
        from app.db.pg.store import open_pg_bundle
    except ImportError as exc:  # pragma: no cover - depends on wave-1 code
        raise Unavailable(
            "PostgreSQL backend is not available: app/db/pg/store.py is missing"
        ) from exc
    return await open_pg_bundle(dsn, pool_size=pool_size)


async def create_store(
    *,
    backend: str | None = None,
    sqlite_path: Path | str | None = None,
    pg_dsn: str | None = None,
    env: Mapping[str, str] | None = None,
    migrate: bool = True,
    pool_size: int = 10,
) -> StoreBundle:
    """Build a bundle for ``backend`` (default: from ``SHIELD_STORE``)."""
    source = os.environ if env is None else env
    chosen = resolve_backend(backend, source)
    if chosen == "pg":
        dsn = pg_dsn or source.get("SHIELD_PG_DSN") or ""
        if not dsn:
            raise Unavailable("SHIELD_STORE=pg requires SHIELD_PG_DSN")
        return await open_pg(dsn, pool_size=pool_size)
    path = sqlite_path or source.get("DATABASE_PATH") or DEFAULT_SQLITE_PATH
    return await open_sqlite(path, migrate=migrate)


# Backwards-friendly alias: the plan refers to `create_store(settings)`.
open_store = create_store


def describe(bundle: StoreBundle) -> dict[str, Any]:
    """Small dict for /api/ready and logs (no DSN, no secrets)."""
    return {"backend": bundle.backend}


__all__ = [
    "BACKENDS",
    "DEFAULT_SQLITE_PATH",
    "StoreBundle",
    "backend_from_env",
    "create_store",
    "describe",
    "open_pg",
    "open_sqlite",
    "open_store",
    "resolve_backend",
]
