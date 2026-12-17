"""Fresh scoped membership and sanction guards, without VK role inference."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import aiosqlite

from app.commands import Access
from app.db.vk_storage.scoped import ChatRef, ScopedStore, ScopeError, UserRef
from app.vk.transport.client import JsonValue, VkParam
from app.vk.transport.errors import VkApiError, VkAuthError, VkError, VkTransientError
from app.vk.transport.events import (
    CHAT_BASE,
    ButtonPress,
    Event,
    IncomingMessage,
    MemberChange,
    ServiceAction,
)

_PAGE = 200
_MAX_PAGES = 16
_MAX_ID = 2**63 - 1
logger = logging.getLogger(__name__)


class MethodClient(Protocol):
    async def call(self, method: str, params: Mapping[str, VkParam]) -> JsonValue: ...


def is_human(user_id: object) -> bool:
    return type(user_id) is int and 0 < user_id < CHAT_BASE


def matches_event(event: Event, chat: ChatRef, bot_id: int) -> bool:
    return (
        chat.platform == "vk" and type(event.bot_id) is int
        and event.bot_id == bot_id == chat.bot_id
        and type(event.native_peer_id) is int and event.native_peer_id == chat.native_peer_id
        and (event.chat_id is None or type(event.chat_id) is int and event.chat_id == chat.chat_id)
    )


@dataclass(frozen=True, slots=True)
class Member:
    user_id: int
    is_admin: bool | None
    is_owner: bool | None
    can_kick: bool | None
    is_message_request: bool = False

    @property
    def admin(self) -> bool | None:
        if self.is_admin is True or self.is_owner is True:
            return True
        if self.is_admin is False and self.is_owner is False:
            return False
        return None


@dataclass(frozen=True, slots=True)
class Conversation:
    state: str | None
    title: str | None
    owner_id: int | None = None
    admin_ids: frozenset[int] = frozenset()
    can_moderate: bool = False
    can_change_pin: bool = False
    roles_complete: bool = False


class Guard(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    RETRYABLE = "retryable"


class ChatConnection(StrEnum):
    ALLOWED = "allowed"
    BOT_ABSENT = "bot_absent"
    VK_ACCESS_DENIED = "vk_access_denied"
    ROLE_UNCONFIRMED = "role_unconfirmed"
    VK_UNVERIFIED = "vk_unverified"


class _InvalidMembership(ValueError):
    pass


def _flag(row: dict, name: str) -> bool | None:
    if name not in row:
        return None
    value = row[name]
    if type(value) not in (bool, int) or value not in (0, 1):
        raise _InvalidMembership
    return bool(value)


def _member(row: object, peer: int) -> Member:
    if not isinstance(row, dict):
        raise _InvalidMembership
    member = row.get("member_id")
    if type(member) is not int or not -_MAX_ID <= member < CHAT_BASE or member == 0:
        raise _InvalidMembership
    if "peer_id" in row and (type(row["peer_id"]) is not int or row["peer_id"] != peer):
        raise _InvalidMembership
    return Member(
        member, _flag(row, "is_admin"), _flag(row, "is_owner"), _flag(row, "can_kick"),
        _flag(row, "is_message_request") is True,
    )


class Directory:
    """The configured community is the only provider scope; never fall back to cached roles."""

    def __init__(
        self, client: MethodClient, store: ScopedStore, *, clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._store = store
        self._clock = clock

    async def conversation(self, event: ServiceAction, chat: ChatRef) -> Conversation | None:
        if not matches_event(event, chat, self._store.bot_id) or chat.peer_kind != "conversation":
            return None
        return await self.conversation_state(chat)

    async def verify_join(self, event: MemberChange, chat: ChatRef) -> bool:
        """Corroborate a join hint without taking its actor to be a verified adder."""
        if event.action not in {"chat_invite_user", "chat_invite_user_by_link"}:
            return False
        return await self._verify_member_action(event, chat)

    async def verify_departure(self, event: MemberChange, chat: ChatRef) -> bool:
        """Require a matching service message and a complete fresh member snapshot."""
        if event.action != "chat_kick_user" or not await self._verify_member_action(event, chat):
            return False
        try:
            return event.member_id not in await self._snapshot(chat)
        except VkAuthError:
            raise
        except (_InvalidMembership, ScopeError, aiosqlite.Error, VkError):
            return False

    async def _verify_member_action(self, event: MemberChange, chat: ChatRef) -> bool:
        if (
            not matches_event(event, chat, self._store.bot_id) or chat.peer_kind != "conversation"
            or not is_human(event.member_id) or type(event.cmid) is not int or event.cmid <= 0
            or type(event.occurred_at) is not int or event.occurred_at <= 0
        ):
            return False
        try:
            result = await self._client.call("messages.getByConversationMessageId", {
                "peer_id": chat.native_peer_id, "conversation_message_ids": [event.cmid],
            })
        except VkAuthError:
            raise
        except VkError:
            return False
        if not isinstance(result, dict) or type(result.get("count")) is not int:
            return False
        items = result.get("items")
        if (result["count"] != 1 or not isinstance(items, list) or len(items) != 1
                or not isinstance(row := items[0], dict)):
            return False
        action = row.get("action")
        return (all(type(row.get(key)) is int and row[key] == expected for key, expected in (
            ("peer_id", chat.native_peer_id), ("conversation_message_id", event.cmid),
            ("date", event.occurred_at),
        )) and isinstance(action, dict) and action.get("type") == event.action
            and type(action.get("member_id")) is int and action["member_id"] == event.member_id)

    async def conversation_state(self, chat: ChatRef) -> Conversation | None:
        return await self._conversation_state(chat)

    async def _conversation_state(
        self, chat: ChatRef, *, for_connection: bool = False,
    ) -> Conversation | None:
        if (
            chat.platform != "vk" or chat.bot_id != self._store.bot_id
            or chat.peer_kind != "conversation" or chat.native_peer_id <= CHAT_BASE
            or await self._store.resolve_chat(chat.native_peer_id) != chat
        ):
            return None
        params: dict[str, VkParam] = {"peer_ids": [chat.native_peer_id]}
        if for_connection:
            params["group_id"] = self._store.bot_id
        try:
            result = await self._client.call("messages.getConversationsById", params)
        except VkAuthError:
            raise
        except VkError as exc:
            if for_connection:
                self._log_connection_probe("messages.getConversationsById", exc)
            return None
        if not isinstance(result, dict) or type(result.get("count")) is not int:
            return None
        items = result.get("items")
        if (result["count"] != 1 or not isinstance(items, list) or len(items) != 1
                or not isinstance(row := items[0], dict)):
            return None
        peer, settings = row.get("peer"), row.get("chat_settings")
        if (
            not isinstance(peer, dict) or peer.get("type") != "chat"
            or type(peer.get("id")) is not int or peer["id"] != chat.native_peer_id
        ):
            if for_connection:
                raise _InvalidMembership
            return None
        if not isinstance(settings, dict):
            return None
        state, title = settings.get("state"), settings.get("title")
        if not isinstance(state, str) or state not in {"in", "left", "kicked", "out"}:
            state = None
        if not isinstance(title, str) or not title.isprintable() or not 1 <= len(title) <= 256:
            title = None
        owner_id = settings.get("owner_id")
        admins = settings.get("admin_ids")
        admin_ids = (frozenset(uid for uid in admins if is_human(uid))
                     if isinstance(admins, list) else frozenset())
        roles_complete = is_human(owner_id) and isinstance(admins, list) and all(
            type(uid) is int and -_MAX_ID <= uid < CHAT_BASE and uid != 0 for uid in admins
        )
        acl = settings.get("acl")
        return Conversation(
            state, title, owner_id if is_human(owner_id) else None, admin_ids,
            isinstance(acl, dict) and acl.get("can_moderate") is True,
            isinstance(acl, dict) and acl.get("can_change_pin") is True,
            roles_complete,
        )

    async def panel_acl(self, chat: ChatRef) -> tuple[bool, bool]:
        """Provider ACL of this community: delete others' messages, change pin."""
        try:
            current = await self._conversation_state(chat, for_connection=True)
        except (_InvalidMembership, ScopeError, aiosqlite.Error):
            return False, False
        if current is None or current.state != "in":
            return False, False
        return current.can_moderate, current.can_change_pin

    @staticmethod
    def _log_connection_probe(method: str, exc: VkError) -> None:
        logger.info("VK chat connection: %s failed (%s, api_code=%s)", method,
                    type(exc).__name__, exc.code if isinstance(exc, VkApiError) else None)

    async def connection_authority(
        self, event: IncomingMessage, chat: ChatRef,
    ) -> tuple[ChatConnection, str | None]:
        """Use native VK roles for linking only; never grant rights to other commands."""
        actor = event.native_author_id
        if (not matches_event(event, chat, self._store.bot_id) or chat.peer_kind != "conversation"
                or not is_human(actor)):
            return ChatConnection.VK_UNVERIFIED, None
        try:
            current = await self._conversation_state(chat, for_connection=True)
        except _InvalidMembership:
            return ChatConnection.VK_UNVERIFIED, None
        state = current.state if current is not None else None
        title = current.title if current is not None else None
        if state in {"left", "kicked", "out"}:
            return ChatConnection.BOT_ABSENT, None
        native_admin = bool(current and (actor == current.owner_id or actor in current.admin_ids))
        if state == "in" and native_admin:
            return ChatConnection.ALLOWED, title

        try:
            members = await self._snapshot(chat, for_connection=True)
        except VkAuthError:
            raise
        except VkError as exc:
            self._log_connection_probe("messages.getConversationMembers", exc)
            if isinstance(exc, VkApiError) and exc.code == 917:
                return ChatConnection.VK_ACCESS_DENIED, None
            return ChatConnection.VK_UNVERIFIED, None
        except (_InvalidMembership, ScopeError, aiosqlite.Error):
            return ChatConnection.VK_UNVERIFIED, None
        if state != "in":
            bot = members.get(-self._store.bot_id)
            if bot is None or bot.is_message_request:
                return ChatConnection.VK_UNVERIFIED, None
        member = members.get(actor)
        if (member is None or member.is_message_request
                or not (native_admin or member.admin is True)):
            return ChatConnection.ROLE_UNCONFIRMED, None
        return ChatConnection.ALLOWED, title

    async def _snapshot(self, chat: ChatRef, *, for_connection: bool = False) -> dict[int, Member]:
        peer = chat.native_peer_id
        if (
            chat.platform != "vk" or chat.bot_id != self._store.bot_id
            or chat.peer_kind != "conversation" or peer is None or peer <= CHAT_BASE
            or await self._store.get_chat(chat) is None
        ):
            raise _InvalidMembership
        count = None
        members: dict[int, Member] = {}
        for _ in range(_MAX_PAGES):
            params: dict[str, VkParam] = {"peer_id": peer, "offset": len(members), "count": _PAGE}
            if for_connection:
                params["group_id"] = self._store.bot_id
            response = await self._client.call("messages.getConversationMembers", params)
            if not isinstance(response, dict):
                raise _InvalidMembership
            total, rows = response.get("count"), response.get("items")
            if (
                type(total) is not int or not 0 <= total <= _PAGE * _MAX_PAGES
                or count is not None and count != total
                or not isinstance(rows, list) or len(rows) > _PAGE
                or not len(members) + len(rows) <= total or not rows and len(members) != total
            ):
                raise _InvalidMembership
            count = total
            for row in rows:
                member = _member(row, peer)
                if member.user_id in members:
                    raise _InvalidMembership
                members[member.user_id] = member
            if len(members) == count:
                return members
        raise _InvalidMembership

    async def member(self, chat: ChatRef, user: UserRef) -> Member | None:
        """A missing or unverifiable current member is not proof of non-admin status."""
        if user.platform != "vk":
            return None
        try:
            member = (await self._snapshot(chat)).get(user.user_id)
        except (_InvalidMembership, ScopeError, aiosqlite.Error, VkError):
            return None
        return member if member is not None and not member.is_message_request else None

    async def _panel_member(self, chat: ChatRef, member: Member | None) -> Member | None:
        if member is None or member.is_message_request or member.admin is not None:
            return member
        # Some responses omit false is_admin/is_owner flags on regular members.
        current = await self._conversation_state(chat, for_connection=True)
        if current is None or current.state != "in":
            return member
        owner = member.user_id == current.owner_id
        admin = member.user_id in current.admin_ids
        if owner or admin or current.roles_complete:
            return Member(member.user_id, admin, owner, member.can_kick)
        return member

    async def panel_member(self, chat: ChatRef, user: UserRef) -> Member | None:
        try:
            member = (await self._snapshot(chat, for_connection=True)).get(user.user_id)
            member = await self._panel_member(chat, member)
        except VkAuthError:
            raise
        except (_InvalidMembership, ScopeError, aiosqlite.Error, VkError):
            return None
        return member if member is not None and not member.is_message_request else None

    async def resolve_nickname(self, chat: ChatRef, username: str) -> UserRef | None:
        """The provider's exact user mapping is only a target hint, never a role."""
        if (chat.platform != "vk" or chat.bot_id != self._store.bot_id
                or chat.peer_kind != "conversation"
                or re.fullmatch(r"[a-zA-Z0-9_]{1,32}", username) is None):
            return None
        try:
            before = await self._store.get_chat(chat)
            if before is None or not before.enabled:
                return None
            cached = await self._store.unique_nickname(chat, username)
            if cached is not None and await self._matches_nickname(cached, username):
                target = cached
            else:
                data = await self._client.call("utils.resolveScreenName", {"screen_name": username})
                if (not isinstance(data, dict) or data.get("type") != "user"
                        or not is_human(data.get("object_id"))):
                    return None
                target = UserRef("vk", data["object_id"])
            if await self.member(chat, target) is None:
                return None
            after = await self._store.get_chat(chat)
            if after is None or not after.enabled or after.org_id != before.org_id:
                return None
            if target != cached:
                await self._store.remember_nickname(chat, target, username, org_id=before.org_id)
            return target
        except VkAuthError:
            raise
        except (ScopeError, aiosqlite.Error, VkError):
            return None

    async def _matches_nickname(self, target: UserRef, username: str) -> bool:
        if not is_human(target.user_id):
            return False
        data = await self._client.call("users.get", {
            "user_ids": target.user_id, "fields": "screen_name",
            "from_group_id": self._store.bot_id,
        })
        if not isinstance(data, list) or len(data) != 1 or not isinstance(row := data[0], dict):
            return False
        name = row.get("screen_name")
        return (type(row.get("id")) is int and row["id"] == target.user_id
                and "deactivated" not in row and "error" not in row
                and isinstance(name, str) and name.lower() == username.lower())

    async def _role(self, chat: ChatRef, user: UserRef, member: Member | None) -> Access:
        if member is None or member.is_message_request:
            return Access.ALL
        if member.admin is True:
            return Access.ADMIN
        role = await self._store.get_staff_role(chat, user)
        return {"moderator": Access.MODERATOR, "auditor": Access.AUDITOR}.get(role, Access.ALL)

    async def conversation_access(self, chat: ChatRef, user: UserRef) -> Access:
        """Use only with a separately authenticated actor and independently authorized routing."""
        if user.platform != "vk" or not is_human(user.user_id):
            return Access.ALL
        try:
            return await self._role(chat, user, await self.member(chat, user))
        except (ScopeError, aiosqlite.Error):
            return Access.ALL

    async def access(self, event: Event, chat: ChatRef) -> Access:
        if (
            not isinstance(event, (IncomingMessage, ButtonPress))
            or not matches_event(event, chat, self._store.bot_id)
            or not is_human(event.native_author_id)
        ):
            return Access.ALL
        if chat.peer_kind == "dm":
            if event.native_peer_id != event.native_author_id:
                return Access.ALL
            try:
                return Access.ADMIN if await self._store.get_chat(chat) is not None else Access.ALL
            except (ScopeError, aiosqlite.Error):
                return Access.ALL
        return await self.conversation_access(chat, UserRef("vk", event.native_author_id))

    async def guard_message_admin(self, chat: ChatRef, actor: UserRef) -> Guard:
        """Pin and explicit cleanup require a moderator and bot admin, not a sanction target."""
        if actor.platform != "vk" or not is_human(actor.user_id):
            return Guard.DENIED
        try:
            members = await self._snapshot(chat)
            bot = members.get(-self._store.bot_id)
            if bot is None or bot.admin is not True or bot.is_message_request:
                return Guard.DENIED
            access = await self._role(chat, actor, members.get(actor.user_id))
            return Guard.ALLOWED if access >= Access.MODERATOR else Guard.DENIED
        except VkAuthError:
            raise
        except (VkTransientError, aiosqlite.Error):
            return Guard.RETRYABLE
        except (_InvalidMembership, ScopeError, VkError):
            return Guard.DENIED

    async def verify_bot_admin(self, chat: ChatRef, *, for_connection: bool = False) -> bool:
        try:
            bot = (await self._snapshot(chat, for_connection=for_connection)).get(-self._store.bot_id)
            return bot is not None and bot.admin is True and not bot.is_message_request
        except VkAuthError:
            raise
        except (_InvalidMembership, ScopeError, aiosqlite.Error, VkError):
            return False

    async def guard_target(
        self, chat: ChatRef, target: UserRef, *, actor: UserRef | None = None,
        kick: bool = False, rejoin: bool = False, for_connection: bool = False,
    ) -> Guard:
        """Check bot, target and optional moderator in the same new snapshot.

        ``actor=None`` is reserved for automatic policy; callback payload is never an actor.
        """
        if target.platform != "vk" or not is_human(target.user_id):
            return Guard.DENIED
        if actor is not None and (
            actor.platform != "vk" or not is_human(actor.user_id) or actor == target
        ):
            return Guard.DENIED
        try:
            members = await self._snapshot(chat, for_connection=for_connection)
            bot = members.get(-self._store.bot_id)
            if bot is None or bot.admin is not True or bot.is_message_request:
                return Guard.DENIED
            if actor is not None and await self._role(
                chat, actor, members.get(actor.user_id),
            ) < Access.MODERATOR:
                return Guard.DENIED
            member = members.get(target.user_id)
            if member is None or member.is_message_request:
                return Guard.NOT_FOUND
            if for_connection:
                member = await self._panel_member(chat, member)
            if member.admin is not False or kick and member.can_kick is not True:
                return Guard.DENIED
            now = int(self._clock())
            if await self._store.immunity_until(chat, target, now=now) is not None:
                return Guard.DENIED
            if kick:
                banned = bool(await self._store.active_punishments(
                    chat, target, kinds=("ban",), now=now,
                ))
                if banned != rejoin:
                    return Guard.DENIED
        except VkAuthError:
            raise
        except (VkTransientError, aiosqlite.Error):
            return Guard.RETRYABLE
        except (_InvalidMembership, ScopeError, VkError):
            return Guard.DENIED
        return Guard.ALLOWED
