"""SQLite implementation of the store contract -- the demo backend (default).

This module is the *reference* implementation: the PostgreSQL backend must
behave exactly like it. It adds nothing to the domain, it only wraps what the
bot already used before the scale refactor:

* ``Repositories`` (``app/db/repositories.py``)      -- bot data;
* ``app.services.portal``                            -- portal domain;
* ``web.db_api``                                     -- dashboard read models.

Cursor note: the SQLite demo pages by offset and encodes it as ``"o:<n>"``.
PostgreSQL pages by keyset. Both cursors are opaque to the client, so the web
layer never needs to know which backend answered.
"""

from __future__ import annotations

from typing import Any

import aiosqlite

from app.db import repositories as repos
from app.db.contract.errors import Unavailable
from app.db.contract.models import Chat, ChatFilter, Event, Page  # noqa: F401  (re-exported for typing)
from app.services import portal
from app.services.queue import SqliteQueueStore
from app.services.staff import StaffRepository


def _decode_offset(cursor: str | None) -> int:
    """Opaque offset cursor -> int offset (garbage means "from the start")."""
    if not cursor:
        return 0
    raw = cursor.rsplit(":", 1)[-1]
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _encode_offset(offset: int, limit: int, produced: int, total: int | None) -> str | None:
    """Next cursor when more rows exist, else ``None``."""
    if produced < limit:
        return None
    if total is not None and offset + produced >= total:
        return None
    return f"o:{offset + produced}"


def _slice(items: list[Any], cursor: str | None, limit: int) -> tuple[list[Any], str | None]:
    """Offset-slice an already materialised list (used where SQL has no LIMIT)."""
    offset = _decode_offset(cursor)
    page = items[offset : offset + limit]
    return page, _encode_offset(offset, limit, len(page), len(items))


class SqliteStore:
    """Bot-facing store over an ``aiosqlite`` connection."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn
        self._repos = repos.Repositories.from_connection(conn)

    # -- repository facets -------------------------------------------------
    @property
    def chats(self) -> repos.ChatRepository:
        return self._repos.chats

    @property
    def filters(self) -> repos.FilterRepository:
        return self._repos.filters

    @property
    def whitelist(self) -> repos.WhitelistRepository:
        return self._repos.whitelist

    @property
    def warnings(self) -> repos.WarningRepository:
        return self._repos.warnings

    @property
    def events(self) -> repos.EventRepository:
        return self._repos.events

    @property
    def settings(self) -> repos.SettingsRepository:
        return self._repos.settings

    @property
    def pending_deletes(self) -> repos.PendingDeleteRepository:
        return self._repos.pending_deletes

    @property
    def seen_users(self) -> repos.SeenUsersRepository:
        return self._repos.seen_users

    @property
    def punishments(self) -> repos.PunishmentRepository:
        return self._repos.punishments

    @property
    def immunities(self) -> repos.ImmunityRepository:
        return self._repos.immunities

    @property
    def staff(self) -> StaffRepository:
        return self._repos.staff

    @property
    def queue_store(self) -> SqliteQueueStore:
        return SqliteQueueStore(self._repos)

    @property
    def chat_roles(self) -> repos.ChatRoleRepository:
        return self._repos.chat_roles

    # -- lifecycle ---------------------------------------------------------
    async def ping(self) -> bool:
        try:
            async with self.conn.execute("SELECT 1") as cur:
                await cur.fetchone()
        except Exception:  # noqa: BLE001 - liveness probe must never raise
            return False
        return True

    async def close(self) -> None:
        await self.conn.close()


class SqlitePortalStore:
    """Portal domain over an ``aiosqlite`` connection (thin delegation)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def register_account(self, telegram_id, email, password, *, now=None):
        return await portal.register_account(self.conn, telegram_id, email, password, now=now)

    async def authenticate(self, login, password):
        return await portal.authenticate(self.conn, login, password)

    async def get_account_email(self, telegram_id):
        return await portal.get_account_email(self.conn, telegram_id)

    async def create_org(self, owner_id, *, name=None, now=None):
        return await portal.create_org(self.conn, owner_id, name=name, now=now)

    async def list_orgs(self, telegram_id):
        return await portal.list_orgs(self.conn, telegram_id)

    async def get_org(self, org_id):
        return await portal.get_org(self.conn, org_id)

    async def rename_org(self, org_id, telegram_id, name, *, now=None):
        return await portal.rename_org(self.conn, org_id, telegram_id, name, now=now)

    async def touch_profile(self, telegram_id, *, first_name=None, last_name=None, now=None):
        return await portal.touch_profile(
            self.conn, telegram_id, first_name=first_name, last_name=last_name, now=now
        )

    async def get_profile(self, telegram_id):
        return await portal.get_profile(self.conn, telegram_id)

    async def get_membership(self, org_id, telegram_id):
        return await portal.get_membership(self.conn, org_id, telegram_id)

    async def link_chat(self, chat_id: int, added_by: int, *, now: int | None = None) -> int | None:
        try:
            return await portal.link_chat(self.conn, chat_id, added_by, now=now)
        except aiosqlite.Error as exc:
            raise Unavailable("не удалось привязать чат в SQLite") from exc

    async def list_roles(self, org_id):
        return await portal.list_roles(self.conn, org_id)

    async def role_permissions(self, org_id, role_key):
        return await portal.role_permissions(self.conn, org_id, role_key)

    async def member_permissions(self, org_id, telegram_id):
        return await portal.member_permissions(self.conn, org_id, telegram_id)

    async def ensure_permission(self, org_id, telegram_id, perm):
        return await portal.ensure_permission(self.conn, org_id, telegram_id, perm)

    async def create_role(self, org_id, telegram_id, key, name, perms, *, now=None):
        return await portal.create_role(self.conn, org_id, telegram_id, key, name, perms, now=now)

    async def create_connect_code(self, org_id, telegram_id, *, now=None, ttl=300):
        return await portal.create_connect_code(self.conn, org_id, telegram_id, now=now, ttl=ttl)

    async def create_invite_code(self, org_id, telegram_id, role_key, *, now=None, ttl=604800):
        return await portal.create_invite_code(
            self.conn, org_id, telegram_id, role_key, now=now, ttl=ttl
        )

    async def redeem_code(self, code, telegram_id, *, now=None):
        return await portal.redeem_code(self.conn, code, telegram_id, now=now)

    async def create_session(self, telegram_id, *, active_org_id=None, now=None):
        return await portal.create_session(
            self.conn, telegram_id, active_org_id=active_org_id, now=now
        )

    async def resolve_session(self, token, *, now=None):
        return await portal.resolve_session(self.conn, token, now=now)

    async def purge_expired_sessions(self, *, now=None):
        return await portal.purge_expired_sessions(self.conn, now=now)

    async def destroy_session(self, token):
        return await portal.destroy_session(self.conn, token)

    async def select_org(self, token, org_id, telegram_id):
        return await portal.select_org(self.conn, token, org_id, telegram_id)

    async def members(self, org_id):
        return await portal.members(self.conn, org_id)


class SqliteAnalyticsStore:
    """Dashboard read models over an ``aiosqlite`` connection.

    ``web.db_api`` is imported lazily so ``app`` never imports ``web`` at module
    import time (that would be a cycle: web -> app.db -> web).
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    @staticmethod
    def _api():
        from web import db_api

        return db_api

    async def get_health(self):
        return await self._api().get_health(self.conn)

    async def list_chats(self, *, now=None, org_id=None, cursor=None, limit=100):
        rows = await self._api().list_chats(self.conn, now=now, org_id=org_id)
        page, next_cursor = _slice(rows, cursor, limit)
        return {"items": page, "total": len(rows), "next_cursor": next_cursor}

    async def get_chat(self, chat_id, *, now=None, org_id=None):
        return await self._api().get_chat(self.conn, chat_id, now=now, org_id=org_id)

    async def list_events(
        self,
        *,
        chat_id=None,
        verdict=None,
        rule_id=None,
        limit=100,
        cursor=None,
        org_id=None,
    ):
        offset = _decode_offset(cursor)
        payload = await self._api().list_events(
            self.conn,
            chat_id=chat_id,
            verdict=verdict,
            rule_id=rule_id,
            limit=limit,
            offset=offset,
            org_id=org_id,
        )
        payload["next_cursor"] = _encode_offset(
            offset, limit, len(payload.get("items") or []), payload.get("total")
        )
        return payload

    async def list_quarantine(self, *, limit=100, cursor=None, org_id=None):
        # Курсор отдаётся и принимается keyset-ом (как в PG-аналитике), поэтому
        # страницы не «съезжают» при закрытии карантина между запросами.
        return await self._api().list_quarantine(
            self.conn, limit=limit, after=cursor, org_id=org_id
        )

    async def dashboard_stats(self, *, days=14, now=None, org_id=None):
        return await self._api().dashboard_stats(self.conn, days=days, now=now, org_id=org_id)

    async def list_rules(self, *, chat_id=None, org_id=None):
        return await self._api().list_rules(self.conn, chat_id=chat_id, org_id=org_id)

    async def link_graph(self, *, chat_id=None, limit=60, org_id=None):
        return await self._api().link_graph(self.conn, chat_id=chat_id, limit=limit, org_id=org_id)

    async def list_users(self, *, chat_id=None, limit=200, cursor=None, org_id=None):
        return await self._api().list_users(
            self.conn, chat_id=chat_id, limit=limit, after=cursor, org_id=org_id
        )

    async def list_punishments(self, *, chat_id=None, limit=100, cursor=None, org_id=None):
        return await self._api().list_punishments(
            self.conn, chat_id=chat_id, limit=limit, after=cursor, org_id=org_id
        )

    async def ping(self) -> bool:
        try:
            async with self.conn.execute("SELECT 1") as cur:
                await cur.fetchone()
        except (aiosqlite.Error, Unavailable):
            return False
        return True


__all__ = ["SqliteAnalyticsStore", "SqlitePortalStore", "SqliteStore"]
