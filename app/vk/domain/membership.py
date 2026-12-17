"""Fresh scoped membership and sanction guards, without VK role inference."""

from __future__ import annotations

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
from app.vk.transport.errors import VkAuthError, VkError, VkTransientError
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


class Guard(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    RETRYABLE = "retryable"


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
        if (
            chat.platform != "vk" or chat.bot_id != self._store.bot_id
            or chat.peer_kind != "conversation" or chat.native_peer_id <= CHAT_BASE
            or await self._store.resolve_chat(chat.native_peer_id) != chat
        ):
            return None
        try:
            result = await self._client.call(
                "messages.getConversationsById", {"peer_ids": [chat.native_peer_id]},
            )
        except VkAuthError:
            raise
        except VkError:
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
            or not isinstance(settings, dict)
        ):
            return None
        state, title = settings.get("state"), settings.get("title")
        if not isinstance(state, str) or state not in {"in", "left", "kicked"}:
            state = None
        if not isinstance(title, str) or not title.isprintable() or not 1 <= len(title) <= 256:
            title = None
        return Conversation(state, title)

    async def _snapshot(self, chat: ChatRef) -> dict[int, Member]:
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
            response = await self._client.call(
                "messages.getConversationMembers", {"peer_id": peer, "offset": len(members),
                                                    "count": _PAGE},
            )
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

    async def verify_bot_admin(self, chat: ChatRef) -> bool:
        try:
            bot = (await self._snapshot(chat)).get(-self._store.bot_id)
            return bot is not None and bot.admin is True and not bot.is_message_request
        except VkAuthError:
            raise
        except (_InvalidMembership, ScopeError, aiosqlite.Error, VkError):
            return False

    async def guard_target(
        self, chat: ChatRef, target: UserRef, *, actor: UserRef | None = None,
        kick: bool = False, rejoin: bool = False,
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
            members = await self._snapshot(chat)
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
