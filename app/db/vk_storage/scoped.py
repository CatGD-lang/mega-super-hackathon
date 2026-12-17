"""SQLite business stores for a single VK community. No SQL escape hatch."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

import aiosqlite

from app.analysis.base import Verdict
from app.db.database import connect
from app.db.event_provenance import DeleteTarget
from app.db.incident_text_store import SqliteIncidentTextStore, store_incident_text
from app.db.repositories import (
    Chat,
    ChatFilter,
    ChatRepository,
    Event,
    EventRepository,
    FilterRepository,
    ImmunityRepository,
    PendingDelete,
    PendingDeleteRepository,
    Platform,
    PunishmentRecord,
    PunishmentRepository,
    SeenUser,
    SeenUsersRepository,
    Warning,
    WarningRepository,
    WhitelistEntry,
    WhitelistRepository,
    _now,
)
from app.services.staff import ROLES, StaffMember

VK_CHAT_ID_FIRST = -(2**52)
VK_CHAT_ID_MIN = -(2**53 - 1)
PeerKind = Literal["dm", "conversation"]
_T = TypeVar("_T")


class ScopeError(ValueError):
    """The requested identity does not belong to this store."""


def _positive(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 2**63 - 1


@dataclass(frozen=True, slots=True)
class ChatRef:
    platform: Platform
    chat_id: int
    bot_id: int | None = None
    native_peer_id: int | None = None
    peer_kind: PeerKind | None = None

    def __post_init__(self) -> None:
        if self.platform not in ("telegram", "vk") or type(self.chat_id) is not int:
            raise ScopeError("invalid chat identity")
        reserved = VK_CHAT_ID_MIN <= self.chat_id <= VK_CHAT_ID_FIRST
        if self.platform == "vk":
            if (
                not reserved
                or not _positive(self.bot_id)
                or not _positive(self.native_peer_id)
                or self.peer_kind not in ("dm", "conversation")
            ):
                raise ScopeError("invalid VK chat identity")
        elif reserved:
            raise ScopeError("Telegram chat ID is in the VK reserve")


@dataclass(frozen=True, slots=True)
class UserRef:
    platform: Platform
    user_id: int

    def __post_init__(self) -> None:
        # Negative native actors can represent VK communities.
        if (
            self.platform not in ("telegram", "vk")
            or type(self.user_id) is not int
            or not -(2**63) <= self.user_id <= 2**63 - 1
            or self.user_id == 0
        ):
            raise ScopeError("invalid user identity")


@dataclass(frozen=True, slots=True)
class MessageRef:
    chat: ChatRef
    message_id: int  # Telegram message ID or VK conversation_message_id, never global VK ID.
    global_id: int | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.chat, ChatRef)
            or not _positive(self.message_id)
            or (self.global_id is not None and not _positive(self.global_id))
        ):
            raise ScopeError("invalid message identity")


_PRIMARY_KEYS = {
    "chats": ("chat_id",),
    "chat_filters": ("platform", "chat_id", "detector"),
    "whitelist": ("platform", "chat_id", "user_id"),
    "warnings": ("id",),
    "events": ("id",),
    "pending_deletes": ("id",),
    "seen_users": ("platform", "chat_id", "user_id"),
    "punishments": ("id",),
    "staff": ("platform", "chat_id", "user_id"),
    "chat_rules": ("platform", "chat_id"),
    "reports": ("id",),
    "immunities": ("platform", "chat_id", "user_id"),
    "lockdowns": ("platform", "chat_id", "kind"),
    "chat_roles": ("platform", "chat_id", "user_id"),
    "incident_texts": ("platform", "event_id"),
    "portal_accounts": ("platform", "telegram_id"),
    "portal_orgs": ("id",),
    "portal_members": ("org_id", "platform", "telegram_id"),
    "portal_roles": ("org_id", "key"),
    "portal_codes": ("code",),
    "portal_sessions": ("token",),
    "portal_profiles": ("platform", "telegram_id"),
    "portal_avatars": ("platform", "telegram_id"),
    "rating_settings": ("platform", "chat_id"),
    "rating_first_joins": ("platform", "chat_id", "user_id"),
    "project_branding": ("id",),
    "message_feed_groups": ("platform", "chat_id"),
    "message_feed": ("platform", "chat_id", "message_id"),
    "message_feed_edits": ("id",),
    "message_feed_budget": ("id",),
    "message_feed_trim": ("is_edit", "entry_id"),
    "feed_actions": ("id",),
    "settings": ("key",),
    "schema_migrations": ("version",),
    "vk_chat_id_counter": ("id",),
}


async def verify_scoped_schema(conn: aiosqlite.Connection) -> None:
    """Fail closed if the scoped business tables do not have the ordered PKs of 027."""
    for table, expected in _PRIMARY_KEYS.items():
        async with conn.execute(
            "SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk", (table,)
        ) as cur:
            actual = tuple(row[0] for row in await cur.fetchall())
        if actual != expected:
            raise RuntimeError(f"unexpected primary key for {table}: {actual!r}")


class ScopedStore:
    """VK store bound to a trusted runtime bot ID and a dedicated SQLite connection.

    Runtime should use :meth:`open`, which checks the migrated schema but does
    not migrate it. The caller of the constructor must supply an already
    verified, dedicated connection. Serialisation prevents one coroutine from
    committing another's multi-statement operation; SQLite locks across processes.
    """

    def __init__(self, conn: aiosqlite.Connection, *, bot_id: int) -> None:
        if not _positive(bot_id):
            raise ScopeError("invalid community ID")
        self._bot_id = bot_id
        self._conn = conn
        self._lock = asyncio.Lock()
        self._chats = ChatRepository(conn, platform="vk")
        self._filters = FilterRepository(conn, platform="vk")
        self._whitelist = WhitelistRepository(conn, platform="vk")
        self._warnings = WarningRepository(conn, platform="vk")
        self._events = EventRepository(conn, platform="vk")
        self._seen_users = SeenUsersRepository(conn, platform="vk")
        self._punishments = PunishmentRepository(conn, platform="vk")
        self._immunities = ImmunityRepository(conn, platform="vk")
        self._deletes = PendingDeleteRepository(conn, platform="vk", bot_id=bot_id)
        self._texts = SqliteIncidentTextStore(conn, platform="vk", bot_id=bot_id)

    @property
    def bot_id(self) -> int:
        return self._bot_id

    @classmethod
    async def open(cls, path: Path | str, *, bot_id: int) -> ScopedStore:
        conn = await connect(path)
        try:
            await verify_scoped_schema(conn)
            return cls(conn, bot_id=bot_id)
        except BaseException:
            await conn.close()
            raise

    async def close(self) -> None:
        async with self._lock:
            await self._conn.close()

    async def _resolve(
        self, key: Literal["chat_id", "native_peer_id"], value: int
    ) -> ChatRef | None:
        async with self._conn.execute(
            f"SELECT chat_id, native_peer_id, peer_kind FROM chats "
            f"WHERE platform = 'vk' AND bot_id = ? AND {key} = ?",
            (self._bot_id, value),
        ) as cur:
            row = await cur.fetchone()
        return ChatRef("vk", row[0], self._bot_id, row[1], row[2]) if row else None

    async def resolve_chat(self, native_peer_id: int) -> ChatRef | None:
        if not _positive(native_peer_id):
            raise ScopeError("invalid VK peer ID")
        async with self._lock:
            return await self._resolve("native_peer_id", native_peer_id)

    async def resolve_feed_chat(
        self, native_peer_id: int, *, include_disabled: bool = False,
    ) -> ChatRef | None:
        """Resolve an explicitly connected VK conversation for this community."""
        if not _positive(native_peer_id):
            raise ScopeError("invalid VK peer ID")
        async with self._lock, self._conn.execute(
            """SELECT c.chat_id FROM chats c JOIN message_feed_groups g USING (platform, chat_id)
               JOIN portal_orgs o ON o.id = c.org_id
               WHERE c.platform = 'vk' AND c.bot_id = ? AND c.native_peer_id = ?
                 AND c.peer_kind = 'conversation' AND (c.enabled = 1 OR ?)""",
            (self._bot_id, native_peer_id, include_disabled),
        ) as cur:
            row = await cur.fetchone()
        return ChatRef("vk", row[0], self._bot_id, native_peer_id, "conversation") if row else None

    async def allocate_chat(
        self,
        native_peer_id: int,
        peer_kind: PeerKind,
        *,
        title: str | None = None,
        now: int | None = None,
    ) -> ChatRef:
        if not _positive(native_peer_id) or peer_kind not in ("dm", "conversation"):
            raise ScopeError("invalid VK peer")
        timestamp = _now(now)
        async with self._lock:
            try:
                await self._conn.execute("BEGIN IMMEDIATE")
                existing = await self._resolve("native_peer_id", native_peer_id)
                if existing is None:
                    async with self._conn.execute(
                        """UPDATE vk_chat_id_counter SET next_chat_id = next_chat_id - 1
                           WHERE id = 1 AND next_chat_id BETWEEN ? AND ?
                           RETURNING next_chat_id + 1""",
                        (VK_CHAT_ID_MIN, VK_CHAT_ID_FIRST),
                    ) as cur:
                        row = await cur.fetchone()
                    if row is None:
                        raise RuntimeError("VK chat ID counter missing or exhausted")
                    chat_id = row[0]
                else:
                    if existing.peer_kind != peer_kind:
                        raise ScopeError("VK peer kind changed")
                    chat_id = existing.chat_id
                await self._conn.execute(
                    """
                    INSERT INTO chats(platform, chat_id, bot_id, native_peer_id, peer_kind,
                                      title, created_at, updated_at)
                    VALUES ('vk', ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform, bot_id, native_peer_id) WHERE platform = 'vk'
                    DO UPDATE SET title = COALESCE(excluded.title, chats.title),
                                  updated_at = excluded.updated_at
                    """,
                    (chat_id, self._bot_id, native_peer_id, peer_kind, title, timestamp, timestamp),
                )
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise
        return ChatRef("vk", chat_id, self._bot_id, native_peer_id, peer_kind)

    async def _require(self, chat: ChatRef) -> int:
        if chat.platform != "vk" or chat.bot_id != self._bot_id:
            raise ScopeError("chat belongs to a different community")
        if await self._resolve("chat_id", chat.chat_id) != chat:
            raise ScopeError("chat identity is not registered in this community")
        return chat.chat_id

    @staticmethod
    def _user(user: UserRef) -> int:
        if user.platform != "vk":
            raise ScopeError("user belongs to a different platform")
        return user.user_id

    async def _run(self, chat: ChatRef, call: Callable[[int], Awaitable[_T]]) -> _T:
        async with self._lock:
            try:
                result = await call(await self._require(chat))
                if self._conn.in_transaction:
                    # The best-effort incident hook can swallow a failed INSERT.
                    await self._conn.rollback()
                return result
            except BaseException:
                # Some repository operations perform several writes before committing.
                await self._conn.rollback()
                raise

    async def get_chat(self, chat: ChatRef) -> Chat | None:
        return await self._run(chat, self._chats.get)

    async def update_chat(
        self, chat: ChatRef, *, now: int | None = None, **fields: Any
    ) -> Chat | None:
        if "log_channel_id" in fields:
            raise ScopeError("use set_log_chat for a scoped destination")
        return await self._run(chat, lambda c: self._chats.update(c, now=now, **fields))

    async def set_log_chat(
        self, chat: ChatRef, destination: ChatRef | None, *, now: int | None = None
    ) -> bool:
        """Set a destination after the caller verifies VK access and authorisation."""

        async def write(c: int) -> bool:
            if destination is None:
                return await self._chats.update(c, log_channel_id=None, now=now) is not None
            target_id = await self._require(destination)
            async with self._conn.execute(
                """
                UPDATE chats AS src SET log_channel_id = ?, updated_at = ?
                WHERE src.platform = 'vk' AND src.bot_id = ? AND src.chat_id = ?
                  AND src.org_id > 0 AND EXISTS (
                    SELECT 1 FROM chats dest WHERE dest.platform = src.platform
                      AND dest.org_id = src.org_id AND dest.bot_id = src.bot_id
                      AND dest.chat_id = ? AND dest.peer_kind = 'conversation'
                  )
                """,
                (target_id, _now(now), self._bot_id, c, target_id),
            ) as cur:
                changed = cur.rowcount
            await self._conn.commit()
            return bool(changed)

        return await self._run(chat, write)

    async def resolve_log_chat(self, chat: ChatRef) -> ChatRef | None:
        """Recheck stored destination scope immediately before a delivery."""

        async def read(c: int) -> ChatRef | None:
            async with self._conn.execute(
                """
                SELECT dest.chat_id, dest.native_peer_id, dest.peer_kind FROM chats src
                JOIN chats dest ON dest.platform = src.platform AND dest.bot_id = src.bot_id
                 AND dest.org_id = src.org_id AND dest.chat_id = src.log_channel_id
                WHERE src.platform = 'vk' AND src.bot_id = ? AND src.chat_id = ?
                  AND src.org_id > 0 AND dest.peer_kind = 'conversation'
                """,
                (self._bot_id, c),
            ) as cur:
                row = await cur.fetchone()
            return ChatRef("vk", row[0], self._bot_id, row[1], row[2]) if row else None

        return await self._run(chat, read)

    async def list_filters(self, chat: ChatRef) -> list[ChatFilter]:
        return await self._run(chat, self._filters.list)

    async def set_filter(
        self,
        chat: ChatRef,
        detector: str,
        *,
        enabled: bool = True,
        weight: float = 1.0,
        threshold: int | None = None,
        options: dict[str, Any] | None = None,
    ) -> ChatFilter:
        return await self._run(
            chat,
            lambda c: self._filters.upsert(
                c,
                detector,
                enabled=enabled,
                weight=weight,
                threshold=threshold,
                options=options,
            ),
        )

    async def delete_filter(self, chat: ChatRef, detector: str) -> bool:
        return await self._run(chat, lambda c: self._filters.delete(c, detector))

    async def is_whitelisted(self, chat: ChatRef, user: UserRef) -> bool:
        return await self._run(chat, lambda c: self._whitelist.is_whitelisted(c, self._user(user)))

    async def list_whitelist(self, chat: ChatRef) -> list[WhitelistEntry]:
        return await self._run(chat, self._whitelist.list)

    async def add_whitelist(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        actor: UserRef | None = None,
        reason: str = "",
        now: int | None = None,
    ) -> bool:
        return await self._run(
            chat,
            lambda c: self._whitelist.add(
                c,
                self._user(user),
                added_by=self._user(actor) if actor else None,
                reason=reason,
                now=now,
            ),
        )

    async def remove_whitelist(self, chat: ChatRef, user: UserRef) -> bool:
        return await self._run(chat, lambda c: self._whitelist.remove(c, self._user(user)))

    async def touch_user(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        username: str | None = None,
        full_name: str = "",
        joined: bool = False,
        now: int | None = None,
    ) -> bool:
        return await self._run(
            chat,
            lambda c: self._seen_users.touch(
                c,
                self._user(user),
                username=username,
                full_name=full_name,
                joined=joined,
                now=now,
            ),
        )

    async def get_user(self, chat: ChatRef, user: UserRef) -> SeenUser | None:
        return await self._run(chat, lambda c: self._seen_users.get(c, self._user(user)))

    async def find_user(self, chat: ChatRef, username: str) -> SeenUser | None:
        return await self._run(chat, lambda c: self._seen_users.find_by_username(c, username))

    async def unique_nickname(self, chat: ChatRef, username: str) -> UserRef | None:
        async def read(chat_id: int) -> UserRef | None:
            async with self._conn.execute(
                "SELECT user_id FROM seen_users WHERE platform = 'vk' AND chat_id = ? "
                "AND username = ? COLLATE NOCASE LIMIT 2", (chat_id, username),
            ) as cursor:
                rows = await cursor.fetchall()
            return UserRef("vk", rows[0][0]) if len(rows) == 1 else None

        return await self._run(chat, read)

    async def remember_nickname(
        self, chat: ChatRef, user: UserRef, username: str, *, org_id: int | None,
    ) -> None:
        async def write(chat_id: int) -> None:
            # A directory lookup is not a new message or join. Only enrich an existing row.
            await self._conn.execute(
                """UPDATE seen_users SET username = ?
                   WHERE platform = 'vk' AND chat_id = ? AND user_id = ?
                   AND EXISTS (SELECT 1 FROM chats WHERE platform = 'vk' AND chat_id = ?
                               AND bot_id = ? AND enabled = 1 AND org_id IS ?)""",
                (username, chat_id, self._user(user), chat_id, chat.bot_id, org_id),
            )
            await self._conn.commit()

        await self._run(chat, write)

    async def add_warning(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        moderator: UserRef | None = None,
        rule_id: str | None = None,
        reason: str = "",
        ttl_seconds: int | None = None,
        now: int | None = None,
    ) -> int:
        return await self._run(
            chat,
            lambda c: self._warnings.add(
                c,
                self._user(user),
                moderator_id=self._user(moderator) if moderator else None,
                rule_id=rule_id,
                reason=reason,
                ttl_seconds=ttl_seconds,
                now=now,
            ),
        )

    async def list_warnings(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        now: int | None = None,
        limit: int = 50,
    ) -> list[Warning]:
        return await self._run(
            chat,
            lambda c: self._warnings.list_active(
                c,
                self._user(user),
                now=now,
                limit=limit,
            ),
        )

    async def count_warnings(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        now: int | None = None,
    ) -> int:
        return await self._run(
            chat,
            lambda c: self._warnings.count_active(
                c,
                self._user(user),
                now=now,
            ),
        )

    async def revoke_warning(
        self, chat: ChatRef, warning_id: int, *, now: int | None = None
    ) -> bool:
        return await self._run(
            chat, lambda c: self._warnings.revoke(warning_id, chat_id=c, now=now)
        )

    async def revoke_warnings(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        now: int | None = None,
    ) -> int:
        return await self._run(
            chat,
            lambda c: self._warnings.revoke_all_active(
                c,
                self._user(user),
                now=now,
            ),
        )

    async def grant_immunity(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        until: int,
        actor: UserRef | None = None,
        now: int | None = None,
    ) -> None:
        await self._run(
            chat,
            lambda c: self._immunities.grant(
                c,
                self._user(user),
                until=until,
                granted_by=self._user(actor) if actor else None,
                now=now,
            ),
        )

    async def immunity_until(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        now: int | None = None,
    ) -> int | None:
        return await self._run(chat, lambda c: self._immunities.until(c, self._user(user), now=now))

    async def revoke_immunity(self, chat: ChatRef, user: UserRef) -> bool:
        return await self._run(chat, lambda c: self._immunities.revoke(c, self._user(user)))

    async def add_event(
        self,
        chat: ChatRef,
        *,
        verdict: str,
        message: MessageRef | None = None,
        user: UserRef | None = None,
        score: int = 0,
        findings: list[dict[str, Any]] | None = None,
        action: str = "none",
        rule_id: str | None = None,
        now: int | None = None,
    ) -> int:
        if message is not None and message.chat != chat:
            raise ScopeError("message belongs to a different chat")
        return await self._run(
            chat,
            lambda c: self._events.add(
                c,
                bot_id=self._bot_id,
                message_id=message.message_id if message else None,
                user_id=self._user(user) if user else None,
                verdict=verdict,
                score=score,
                findings=findings,
                action=action,
                rule_id=rule_id,
                now=now,
            ),
        )

    async def get_event(self, chat: ChatRef, event_id: int) -> Event | None:
        return await self._run(
            chat,
            lambda c: self._events.get(
                event_id,
                chat_id=c,
                bot_id=self._bot_id,
            ),
        )

    async def recent_events(self, chat: ChatRef, *, limit: int = 50) -> list[Event]:
        return await self._run(
            chat,
            lambda c: self._events.recent(
                chat_id=c,
                bot_id=self._bot_id,
                limit=limit,
            ),
        )

    async def open_reviews(
        self, chat: ChatRef, *, page: int, page_size: int, after: float,
    ) -> tuple[int, int, list[Event]]:
        if not 1 <= page_size <= 100:
            raise ValueError("Invalid VK review page size")

        async def read(c: int) -> tuple[int, int, list[Event]]:
            # One snapshot: old cases in a moved chat and elapsed cases are not actionable.
            scope, args = self._events._scope(c, self._bot_id)
            scope += " AND action = 'review' AND created_at > ?"
            params = (*args, after)
            await self._conn.execute("BEGIN")
            try:
                async with self._conn.execute(
                    f"SELECT count(*) FROM events WHERE {scope}", params,
                ) as cursor:
                    count = (await cursor.fetchone())[0]
                page_number = max(1, min((count + page_size - 1) // page_size, page))
                async with self._conn.execute(
                    f"SELECT {self._events._COLUMNS} FROM events WHERE {scope} "
                    "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*params, page_size, (page_number - 1) * page_size),
                ) as cursor:
                    rows = await cursor.fetchall()
                return count, page_number, [Event.from_row(row) for row in rows]
            finally:
                await self._conn.rollback()

        return await self._run(chat, read)

    async def chat_statistics(
        self, chat: ChatRef, *, now: int,
    ) -> tuple[str, dict[str, int], int, list[tuple[str, int]]]:
        async def read(c: int) -> tuple[str, dict[str, int], int, list[tuple[str, int]]]:
            scope, params = self._events._scope(c, self._bot_id)
            await self._conn.execute("BEGIN")
            try:
                row = await self._chats.get(c)
                if row is None:
                    raise ScopeError("VK chat no longer exists")
                async with self._conn.execute(
                    f"SELECT verdict, count(*) FROM events WHERE {scope} GROUP BY verdict", params,
                ) as cursor:
                    counts = dict(map(tuple, await cursor.fetchall()))
                async with self._conn.execute(
                    """SELECT count(*) FROM warnings WHERE platform = 'vk' AND chat_id = ?
                       AND org_id IS ? AND revoked_at IS NULL
                       AND (expires_at IS NULL OR expires_at > ?)""", (c, row.org_id, now),
                ) as cursor:
                    warnings = (await cursor.fetchone())[0]
                async with self._conn.execute(
                    f"SELECT rule_id, count(*) AS n FROM events WHERE {scope} "
                    "AND rule_id IS NOT NULL GROUP BY rule_id ORDER BY n DESC, rule_id LIMIT 3",
                    params,
                ) as cursor:
                    rules = [(rule, count) for rule, count in await cursor.fetchall()]
                return row.mode, counts, warnings, rules
            finally:
                await self._conn.rollback()

        return await self._run(chat, read)

    async def mark_event_action(self, chat: ChatRef, event_id: int, action: str) -> bool:
        return await self._run(
            chat,
            lambda c: self._events.mark_action(
                event_id,
                action,
                chat_id=c,
                bot_id=self._bot_id,
            ),
        )

    async def confirm_auto_delete(self, chat: ChatRef, event_id: int, *, now: int) -> None:
        await self._run(
            chat,
            lambda c: self._events.confirm_auto_delete(
                event_id,
                now=now,
                chat_id=c,
                bot_id=self._bot_id,
            ),
        )

    async def delete_target(
        self,
        chat: ChatRef,
        *,
        created_at: int,
        event_id: int,
        org_id: int,
    ) -> DeleteTarget | None:
        if not _positive(org_id):
            raise ScopeError("invalid organisation ID")

        async def read(c: int) -> DeleteTarget | None:
            async with self._conn.execute(
                """
                SELECT e.message_id, c.native_peer_id FROM events e JOIN chats c
                  ON c.platform = e.platform AND c.chat_id = e.chat_id AND c.bot_id = e.bot_id
                WHERE e.platform = 'vk' AND e.bot_id = ? AND e.chat_id = ? AND e.id = ?
                  AND e.created_at = ? AND e.org_id = ? AND c.org_id = e.org_id AND e.message_id > 0
                """,
                (self._bot_id, c, event_id, created_at, org_id),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            return DeleteTarget(event_id, created_at, org_id, c, row[0], self._bot_id, "vk", row[1])

        return await self._run(chat, read)

    async def save_incident_text(
        self,
        chat: ChatRef,
        event_id: int,
        text: str,
        verdict: Verdict,
        *,
        now: int | None = None,
    ) -> bool:
        return await self._run(
            chat,
            lambda c: store_incident_text(
                self._texts,
                event_id,
                c,
                text,
                verdict,
                now=now,
            ),
        )

    async def get_incident_text(
        self,
        chat: ChatRef,
        event_id: int,
        *,
        now: int | None = None,
    ) -> str | None:
        return await self._run(chat, lambda c: self._texts._get(event_id, chat_id=c, now=now))

    async def add_punishment(
        self,
        chat: ChatRef,
        user: UserRef,
        kind: str,
        *,
        source: str,
        effect: Literal["native", "emulated"],
        until: int | None = None,
        moderator: UserRef | None = None,
        reason: str = "",
        event_id: int | None = None,
        now: int | None = None,
    ) -> int:
        return await self._run(
            chat,
            lambda c: self._punishments.add(
                c,
                self._user(user),
                kind,
                source=source,
                effect=effect,
                until=until,
                moderator_id=self._user(moderator) if moderator else None,
                reason=reason,
                event_id=event_id,
                now=now,
            ),
        )

    async def list_punishments(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        limit: int = 50,
    ) -> list[PunishmentRecord]:
        return await self._run(
            chat,
            lambda c: self._punishments.list_for_user(
                c,
                self._user(user),
                limit=limit,
            ),
        )

    async def active_punishments(
        self,
        chat: ChatRef,
        user: UserRef,
        *,
        kinds: tuple[str, ...] = ("mute", "ban"),
        now: int | None = None,
    ) -> list[PunishmentRecord]:
        return await self._run(
            chat,
            lambda c: self._punishments.list_active(
                c,
                self._user(user),
                kinds=kinds,
                now=now,
            ),
        )

    async def revoke_punishment(
        self,
        chat: ChatRef,
        punishment_id: int,
        *,
        now: int | None = None,
    ) -> bool:
        return await self._run(
            chat,
            lambda c: self._punishments.revoke(
                punishment_id,
                chat_id=c,
                now=now,
            ),
        )

    async def revoke_punishments(
        self,
        chat: ChatRef,
        user: UserRef,
        kinds: tuple[str, ...],
        *,
        now: int | None = None,
    ) -> int:
        return await self._run(
            chat,
            lambda c: self._punishments.revoke_active(
                c,
                self._user(user),
                kinds,
                now=now,
            ),
        )

    async def schedule_delete(
        self,
        message: MessageRef,
        delete_at: int,
        *,
        now: int | None = None,
    ) -> None:
        await self._run(
            message.chat,
            lambda c: self._deletes.add(
                c,
                message.message_id,
                delete_at,
                now=now,
            ),
        )

    async def remove_pending_delete(self, message: MessageRef) -> bool:
        return await self._run(message.chat, lambda c: self._deletes.remove(c, message.message_id))

    async def due_deletes(
        self, *, now: int | None = None
    ) -> list[tuple[MessageRef, PendingDelete]]:
        async with self._lock:
            result = []
            for task in await self._deletes.list_due(now=now):
                chat = await self._resolve("chat_id", task.chat_id)
                if chat is not None:
                    result.append((MessageRef(chat, task.message_id), task))
            return result

    async def get_staff_role(self, chat: ChatRef, user: UserRef) -> str | None:
        async def read(c: int) -> str | None:
            async with self._conn.execute(
                "SELECT role FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
                (c, self._user(user)),
            ) as cur:
                row = await cur.fetchone()
            return row[0] if row else None

        return await self._run(chat, read)

    async def set_staff_role(
        self,
        chat: ChatRef,
        user: UserRef,
        role: str,
        *,
        actor: UserRef | None = None,
        now: int | None = None,
    ) -> str:
        if role not in ROLES:
            raise ValueError("unknown staff role")

        async def write(c: int) -> str:
            uid, added_by = self._user(user), self._user(actor) if actor else None
            await self._conn.execute("BEGIN IMMEDIATE")
            async with self._conn.execute(
                "SELECT role FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
                (c, uid),
            ) as cur:
                row = await cur.fetchone()
            if row is not None and row[0] == role:
                await self._conn.commit()
                return "same"
            await self._conn.execute(
                """
                INSERT INTO staff(platform, chat_id, user_id, role, added_by, created_at)
                VALUES ('vk', ?, ?, ?, ?, ?)
                ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                    role = excluded.role, added_by = excluded.added_by
                """,
                (c, uid, role, added_by, _now(now)),
            )
            await self._conn.commit()
            return "added" if row is None else "changed"

        return await self._run(chat, write)

    async def remove_staff(self, chat: ChatRef, user: UserRef) -> bool:
        async def delete(c: int) -> bool:
            async with self._conn.execute(
                "DELETE FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
                (c, self._user(user)),
            ) as cur:
                changed = cur.rowcount
            await self._conn.commit()
            return bool(changed)

        return await self._run(chat, delete)

    async def list_staff(self, chat: ChatRef) -> list[StaffMember]:
        async def read(c: int) -> list[StaffMember]:
            async with self._conn.execute(
                """SELECT chat_id, user_id, role, added_by, created_at FROM staff
                   WHERE platform = 'vk' AND chat_id = ? ORDER BY role, created_at, user_id""",
                (c,),
            ) as cur:
                return [StaffMember(*row) for row in await cur.fetchall()]

        return await self._run(chat, read)
