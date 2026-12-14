"""Store contract: DTOs, protocols and errors shared by SQLite and PostgreSQL.

Import from here, never from a concrete backend:

    from app.db.contract import Chat, Store, NotFound

Backends live in ``app.db.repositories`` (SQLite demo) and ``app.db.pg``
(PostgreSQL production); ``app.db.factory.create_store`` picks one by settings.
"""

from app.db.contract import errors, models, protocol
from app.db.contract.errors import (
    Conflict,
    ContractError,
    NotFound,
    Unavailable,
    ValidationFailed,
)
from app.db.contract.models import (
    Chat,
    ChatFilter,
    ChatRole,
    ChatRule,
    Event,
    Immunity,
    Lockdown,
    Page,
    PendingDelete,
    PunishmentRecord,
    SeenUser,
    StaffMember,
    Warning,
    WhitelistEntry,
    now_ts,
)
from app.db.contract.protocol import (
    AnalyticsStore,
    ChatStore,
    EventStore,
    FilterStore,
    ImmunityStore,
    PendingDeleteStore,
    PortalStore,
    PunishmentStore,
    SeenUserStore,
    SettingsStore,
    Store,
    WarningStore,
    WhitelistStore,
)

__all__ = [
    "AnalyticsStore",
    "Chat",
    "ChatFilter",
    "ChatRole",
    "ChatRule",
    "ChatStore",
    "Conflict",
    "ContractError",
    "Event",
    "EventStore",
    "FilterStore",
    "Immunity",
    "ImmunityStore",
    "Lockdown",
    "NotFound",
    "Page",
    "PendingDelete",
    "PendingDeleteStore",
    "PortalStore",
    "PunishmentRecord",
    "PunishmentStore",
    "SeenUser",
    "SeenUserStore",
    "SettingsStore",
    "StaffMember",
    "Store",
    "Unavailable",
    "ValidationFailed",
    "Warning",
    "WarningStore",
    "WhitelistEntry",
    "WhitelistStore",
    "errors",
    "models",
    "now_ts",
    "protocol",
]
