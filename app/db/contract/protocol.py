"""Store protocols: the only surface handlers/web are allowed to touch.

Three groups, all ``@runtime_checkable`` so a wrong wiring fails loudly in tests
instead of at 3am in production:

* ``Store``      -- the bot's own data (chats, filters, whitelist, warnings,
                    events, settings, pending deletes, seen users, punishments,
                    immunities, staff). ``app.db.repositories.Repositories`` (SQLite) is
                    the reference implementation and matches these signatures
                    exactly, including which arguments are keyword-only.
* ``PortalStore`` -- accounts, organisations, roles, invite codes, sessions.
* ``AnalyticsStore`` -- read models for the web dashboard (always org scoped).

Implementation rules for a backend:

1. Return contract DTOs from ``app.db.contract.models`` -- never driver rows.
2. Rows must be aliased to the SQLite column names (``findings::text AS
   findings_json``) so one ``from_row`` serves every backend.
3. Translate driver exceptions into ``NotFound``/``Conflict``/``Unavailable``.
4. Honour an injected ``now`` (unix seconds). Never call ``time.time()`` inside
   a query; tests freeze time and expect deterministic output.
5. Keyset pagination only: ``cursor`` in, ``next_cursor`` out. No ``OFFSET``
   over history tables.
6. Signatures are frozen. Keyword-only markers are part of the contract: the
   PostgreSQL backend must accept exactly the same calls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from app.db.contract.models import (
    Chat,
    ChatFilter,
    Event,
    Page,
    PendingDelete,
    PunishmentRecord,
    SeenUser,
    Warning,
    WhitelistEntry,
)

if TYPE_CHECKING:
    from app.services.staff import StaffStore


@runtime_checkable
class ChatStore(Protocol):
    """Chats and their settings (``chats`` table)."""

    async def get(self, chat_id: int) -> Chat | None: ...

    async def get_or_create(
        self, chat_id: int, *, title: str | None = None, now: int | None = None
    ) -> Chat: ...

    async def list_enabled(self) -> list[Chat]: ...

    async def update(
        self, chat_id: int, *, now: int | None = None, **fields: Any
    ) -> Chat | None: ...


@runtime_checkable
class FilterStore(Protocol):
    """Per-chat detector overrides (``chat_filters``)."""

    async def upsert(
        self,
        chat_id: int,
        detector: str,
        *,
        enabled: bool = True,
        weight: float = 1.0,
        threshold: int | None = None,
        options: dict[str, Any] | None = None,
    ) -> ChatFilter: ...

    async def get(self, chat_id: int, detector: str) -> ChatFilter | None: ...

    async def list(self, chat_id: int) -> list[ChatFilter]: ...

    async def delete(self, chat_id: int, detector: str) -> bool: ...


@runtime_checkable
class WhitelistStore(Protocol):
    """Users the bot must never punish in a chat."""

    async def add(
        self,
        chat_id: int,
        user_id: int,
        *,
        added_by: int | None = None,
        reason: str = "",
        now: int | None = None,
    ) -> bool: ...

    async def remove(self, chat_id: int, user_id: int) -> bool: ...

    async def is_whitelisted(self, chat_id: int, user_id: int) -> bool: ...

    async def list(self, chat_id: int) -> list[WhitelistEntry]: ...


@runtime_checkable
class WarningStore(Protocol):
    """Strike ledger (``warnings``), including expiry."""

    async def add(
        self,
        chat_id: int,
        user_id: int,
        *,
        moderator_id: int | None = None,
        rule_id: str | None = None,
        reason: str = "",
        ttl_seconds: int | None = None,
        now: int | None = None,
    ) -> int: ...

    async def count_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int: ...

    async def list_active(
        self, chat_id: int, user_id: int, *, now: int | None = None, limit: int = 50
    ) -> list[Warning]: ...

    async def revoke(self, warning_id: int, *, now: int | None = None) -> bool: ...

    async def revoke_all_active(
        self, chat_id: int, user_id: int, *, now: int | None = None
    ) -> int: ...

    async def purge_expired(self, *, now: int | None = None) -> int: ...


@runtime_checkable
class EventStore(Protocol):
    """Moderation journal (``events``, partitioned by month in PostgreSQL)."""

    async def add(
        self,
        chat_id: int,
        *,
        verdict: str,
        message_id: int | None = None,
        user_id: int | None = None,
        score: int = 0,
        findings: list[dict[str, Any]] | None = None,
        action: str = "none",
        rule_id: str | None = None,
        now: int | None = None,
    ) -> int: ...

    async def get(self, event_id: int) -> Event | None: ...

    async def mark_action(self, event_id: int, action: str) -> bool: ...

    async def recent(self, *, chat_id: int | None = None, limit: int = 50) -> list[Event]: ...


@runtime_checkable
class SettingsStore(Protocol):
    """Global key/value settings (``settings``)."""

    async def get(self, key: str, default: str | None = None) -> str | None: ...

    async def set(self, key: str, value: str, *, now: int | None = None) -> None: ...

    async def all(self) -> dict[str, str]: ...


@runtime_checkable
class PendingDeleteStore(Protocol):
    """Bot service messages scheduled for deletion (survives restarts)."""

    async def add(
        self, chat_id: int, message_id: int, delete_at: int, *, now: int | None = None
    ) -> None: ...

    async def remove(self, chat_id: int, message_id: int) -> bool: ...

    async def list_all(self) -> list[PendingDelete]: ...

    async def list_due(self, *, now: int | None = None) -> list[PendingDelete]: ...


@runtime_checkable
class SeenUserStore(Protocol):
    """Who the bot has seen in a chat (needed to resolve @username)."""

    async def touch(
        self,
        chat_id: int,
        user_id: int,
        *,
        username: str | None = None,
        full_name: str = "",
        joined: bool = False,
        now: int | None = None,
    ) -> bool:
        """Return True when this is the first sighting of the user in the chat."""
        ...

    async def get(self, chat_id: int, user_id: int) -> SeenUser | None: ...

    async def find_by_username(self, chat_id: int, username: str) -> SeenUser | None: ...


@runtime_checkable
class PunishmentStore(Protocol):
    """Mutes, bans, kicks, warn-mirrors (``punishments``)."""

    async def add(
        self,
        chat_id: int,
        user_id: int,
        kind: str,
        *,
        source: str,
        until: int | None = None,
        moderator_id: int | None = None,
        reason: str = "",
        event_id: int | None = None,
        now: int | None = None,
    ) -> int: ...

    async def get(self, punishment_id: int) -> PunishmentRecord | None: ...

    async def list_for_user(
        self, chat_id: int, user_id: int, *, limit: int = 50
    ) -> list[PunishmentRecord]: ...

    async def list_active(
        self,
        chat_id: int,
        user_id: int,
        *,
        kinds: tuple[str, ...] = ("mute", "ban"),
        now: int | None = None,
    ) -> list[PunishmentRecord]: ...

    async def revoke(self, punishment_id: int, *, now: int | None = None) -> bool: ...

    async def revoke_active(
        self,
        chat_id: int,
        user_id: int,
        kinds: tuple[str, ...],
        *,
        now: int | None = None,
    ) -> int: ...


@runtime_checkable
class ImmunityStore(Protocol):
    """Temporary immunity from automatic moderation (``/un``)."""

    async def grant(
        self,
        chat_id: int,
        user_id: int,
        *,
        until: int,
        granted_by: int | None = None,
        now: int | None = None,
    ) -> None: ...

    async def until(self, chat_id: int, user_id: int, *, now: int | None = None) -> int | None: ...

    async def is_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> bool: ...

    async def revoke(self, chat_id: int, user_id: int) -> bool: ...

    async def purge_expired(self, *, now: int | None = None) -> int: ...


@runtime_checkable
class Store(Protocol):
    """Everything the bot needs, on one backend connection/pool."""

    chats: ChatStore
    filters: FilterStore
    whitelist: WhitelistStore
    warnings: WarningStore
    events: EventStore
    settings: SettingsStore
    pending_deletes: PendingDeleteStore
    seen_users: SeenUserStore
    punishments: PunishmentStore
    immunities: ImmunityStore

    @property
    def staff(self) -> StaffStore: ...

    async def ping(self) -> bool:
        """Cheap liveness probe (``SELECT 1``); False instead of raising."""
        ...

    async def close(self) -> None: ...


@runtime_checkable
class ChatLinker(Protocol):
    """Record who added the bot and link the chat to their organisation, if any."""

    async def link_chat(self, chat_id: int, added_by: int, *, now: int | None = None) -> int | None:
        """Return the adder's latest org ID, or None; raise Unavailable on DB failure."""
        ...


@runtime_checkable
class PortalStore(ChatLinker, Protocol):
    """Accounts, organisations, roles, codes and sessions (``portal_*``).

    Mirrors ``app/services/portal.py`` one-to-one (that module is the reference
    implementation; ``conn`` is bound by the adapter).
    """

    async def register_account(
        self, telegram_id: int, email: str, password: str, *, now: int | None = None
    ) -> None: ...

    async def authenticate(self, login: int | str, password: str) -> int: ...

    async def get_account_email(self, telegram_id: int) -> str | None: ...

    async def create_org(
        self, owner_id: int, *, name: str | None = None, now: int | None = None
    ) -> dict[str, Any]: ...

    async def list_orgs(self, telegram_id: int) -> list[dict[str, Any]]: ...

    async def get_org(self, org_id: int) -> dict[str, Any] | None: ...

    async def get_membership(self, org_id: int, telegram_id: int) -> str | None: ...

    async def list_roles(self, org_id: int) -> list[dict[str, Any]]: ...

    async def role_permissions(self, org_id: int, role_key: str) -> list[str]: ...

    async def member_permissions(self, org_id: int, telegram_id: int) -> list[str]: ...

    async def ensure_permission(self, org_id: int, telegram_id: int, perm: str) -> None: ...

    async def create_role(
        self,
        org_id: int,
        telegram_id: int,
        key: str,
        name: str,
        perms: list[str],
        *,
        now: int | None = None,
    ) -> dict[str, Any]: ...

    async def create_connect_code(
        self, org_id: int, telegram_id: int, *, now: int | None = None, ttl: int = 300
    ) -> dict[str, Any]: ...

    async def create_invite_code(
        self,
        org_id: int,
        telegram_id: int,
        role_key: str,
        *,
        now: int | None = None,
        ttl: int = 604800,
    ) -> dict[str, Any]: ...

    async def redeem_code(
        self, code: str, telegram_id: int, *, now: int | None = None
    ) -> dict[str, Any]: ...

    async def create_session(
        self,
        telegram_id: int,
        *,
        active_org_id: int | None = None,
        now: int | None = None,
    ) -> str: ...

    async def resolve_session(
        self, token: str, *, now: int | None = None
    ) -> dict[str, Any] | None: ...

    async def purge_expired_sessions(self, *, now: int | None = None) -> int: ...

    async def destroy_session(self, token: str) -> None: ...

    async def select_org(self, token: str, org_id: int, telegram_id: int) -> None: ...

    async def members(self, org_id: int) -> list[dict[str, Any]]: ...


@runtime_checkable
class AnalyticsStore(Protocol):
    """Read models for the dashboard.

    Every method is org scoped:

    * ``org_id=<id>`` -- only that organisation's rows (tenant isolation);
    * ``org_id=None`` -- the demo guest view: a global, unfiltered overview
      (the public showcase has no tenant to scope to);
    * ``org_id=0`` -- "session has no organisation yet": an empty payload.

    The three cases are pinned by ``tests/contract_suite.py`` so both backends
    answer identically; ``None`` must never be treated as "match nothing"
    (a silent empty dashboard) nor as a filter that a signed-in user can use
    to peek at another tenant -- scoping there always comes from the session.

    ``list_*`` returns ``{"items": [...], "next_cursor": str | None}``; the
    optional ``total`` is best effort (may be ``None`` for cheap pages) and
    ``open`` is kept for the quarantine screen. Extra keys are allowed.
    """

    async def get_health(self) -> dict[str, Any]: ...

    async def list_chats(
        self,
        *,
        now: int | None = None,
        org_id: int | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]: ...

    async def get_chat(
        self, chat_id: int, *, now: int | None = None, org_id: int | None = None
    ) -> dict[str, Any] | None: ...

    async def list_events(
        self,
        *,
        chat_id: int | None = None,
        verdict: str | None = None,
        rule_id: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        org_id: int | None = None,
    ) -> dict[str, Any]: ...

    async def list_quarantine(
        self, *, limit: int = 100, cursor: str | None = None, org_id: int | None = None
    ) -> dict[str, Any]: ...

    async def dashboard_stats(
        self, *, days: int = 14, now: int | None = None, org_id: int | None = None
    ) -> dict[str, Any]: ...

    async def list_rules(
        self, *, chat_id: int | None = None, org_id: int | None = None
    ) -> dict[str, Any]: ...

    async def link_graph(
        self, *, chat_id: int | None = None, limit: int = 60, org_id: int | None = None
    ) -> dict[str, Any]: ...

    async def list_users(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 200,
        cursor: str | None = None,
        org_id: int | None = None,
    ) -> dict[str, Any]: ...

    async def list_punishments(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 100,
        cursor: str | None = None,
        org_id: int | None = None,
    ) -> dict[str, Any]: ...


__all__ = [
    "AnalyticsStore",
    "ChatLinker",
    "ChatStore",
    "EventStore",
    "FilterStore",
    "ImmunityStore",
    "Page",
    "PendingDeleteStore",
    "PortalStore",
    "PunishmentStore",
    "SeenUserStore",
    "SettingsStore",
    "Store",
    "WarningStore",
    "WhitelistStore",
]
