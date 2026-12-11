"""Driver-agnostic helpers for PostgreSQL tests.

The project does not pin a driver: ``asyncpg`` is preferred, ``psycopg`` (v3
async) is the fallback, and whichever is installed is used transparently here so
every test file gets identical helpers.

Usage::

    from tests.pg_support import PG_DSN, available, PgRaw

    if not available():
        pytest.skip("SHIELD_PG_DSN is not set")

    async with PgRaw() as db:
        await db.run("SELECT 1")

``PgRaw`` normalises everything to ``list[dict[str, Any]]`` so tests never care
about the driver's row type.
"""

from __future__ import annotations

import os
from typing import Any

PG_DSN = (os.environ.get("SHIELD_PG_DSN") or "").strip()

#: Tables wiped between tests (child-first is unnecessary with CASCADE).
RESET_TABLES = (
    "action_outbox",
    "update_dedup",
    "verdict_cache",
    "stats_daily",
    "chat_counters",
    "incident_texts",
    "reports",
    "staff",
    "chat_rules",
    "immunities",
    "lockdowns",
    "punishments",
    "seen_users",
    "pending_deletes",
    "warnings",
    "events",
    "whitelist",
    "chat_filters",
    "chats",
    "settings",
    "portal_sessions",
    "portal_codes",
    "portal_roles",
    "portal_members",
    "portal_orgs",
    "portal_accounts",
)


def available() -> bool:
    """True when a DSN is configured (tests are skipped otherwise)."""
    return bool(PG_DSN)


def driver_kind() -> str:
    """``asyncpg`` / ``psycopg`` / ``pg8000`` / ``none``."""
    try:
        import asyncpg  # noqa: F401

        return "asyncpg"
    except ImportError:
        pass
    try:
        import psycopg  # noqa: F401

        return "psycopg"
    except ImportError:
        pass
    try:
        import pg8000  # noqa: F401

        return "pg8000"
    except ImportError:
        return "none"


class PgRaw:
    """Minimal async wrapper: ``run``/``fetch`` returning plain dicts."""

    def __init__(self, dsn: str | None = None) -> None:
        self.dsn = dsn or PG_DSN
        self.kind = driver_kind()
        self._conn: Any = None

    async def __aenter__(self) -> PgRaw:
        if self.kind == "asyncpg":
            import asyncpg

            self._conn = await asyncpg.connect(self.dsn)
        elif self.kind == "psycopg":
            import psycopg

            self._conn = await psycopg.AsyncConnection.connect(self.dsn, autocommit=True)
        else:
            raise RuntimeError("no async PostgreSQL driver installed (asyncpg/psycopg)")
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._conn is not None:
            close = getattr(self._conn, "close", None) or getattr(self._conn, "aclose", None)
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await result
            self._conn = None

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        """Run a query that may return rows (driver differences hidden)."""
        if self.kind == "asyncpg":
            rows = await self._conn.fetch(sql, *params)
            return [dict(row) for row in rows]
        from psycopg.rows import dict_row

        async with self._conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params or None)
            if cur.description is None:
                return []
            return list(await cur.fetchall())  # type: ignore[arg-type]

    async def run(self, sql: str, *params: Any) -> None:
        """Run a statement that returns nothing (DDL, TRUNCATE, INSERT)."""
        if self.kind == "asyncpg":
            await self._conn.execute(sql, *params)
            return
        async with self._conn.cursor() as cur:
            await cur.execute(sql, params or None)

    async def reset(self) -> None:
        """Empty every application table (fast, keeps the schema)."""
        existing = await self.fetch(
            """
            SELECT tablename FROM pg_tables
            WHERE schemaname = current_schema() AND tablename = ANY($1::text[])
            """,
            list(RESET_TABLES),
        )
        names = {row["tablename"] for row in existing}
        targets = [name for name in RESET_TABLES if name in names]
        if not targets:
            return
        await self.run(f"TRUNCATE {', '.join(targets)} RESTART IDENTITY CASCADE")


__all__ = ["PG_DSN", "RESET_TABLES", "PgRaw", "available", "driver_kind"]
