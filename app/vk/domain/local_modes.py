"""Manage local VK modes without changing provider permissions directly.

Route parsed COMMANDS to apply with the source org. Run expire_due once on
startup (silent), and every 60s with notify equal to the current send policy.
Before enabling notices, wire the sender to check authorize_notice for every
is_expiry_notice operation, including after restart, before begin_dispatch.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _scope, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.operations import Operation, SQLiteOperations
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.lockdown import format_until
from app.texts import lockdown as texts
from app.texts import ru
from app.utils.duration import MAX_DURATION, MIN_DURATION
from app.vk.domain.commands import EFFECT_DISABLED, STREAM_UNAVAILABLE
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.effects import (
    SanctionExecutor,
    SanctionIntent,
    active_ban,
    active_mode,
    join_stream_intact,
)
from app.vk.domain.membership import Directory, Guard, is_human, matches_event
from app.vk.domain.presentation import template
from app.vk.transport.errors import VkError
from app.vk.transport.events import CHAT_BASE, IncomingMessage, MemberChange

_OFF = {"rooff": "ro", "kickalloff": "raid"}
_ON = {"ro": "ro", "kickall": "raid"}
COMMANDS = frozenset(_OFF) | {"ro", "kickall"}
_NOTICE_PREFIX = "vk-mode-expiry:"
_PERMISSION_BUDGET = 3


def _ended(kind: str, kicked: int, *, expired: bool) -> str:
    if kind == "raid":
        text = texts.RAID_EXPIRED if expired else texts.RAID_OFF
        total = kicked if type(kicked) is int and kicked >= 0 else "нет данных"
        return template(text.format(kicked=total)
                        + "\nРанее исключённые участники не возвращаются автоматически.")
    return template(texts.RO_EXPIRED if expired else texts.RO_OFF.splitlines()[0])


class LocalModes(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, bot_id: int,
        peers: frozenset[int], executor: SanctionExecutor | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        _scope(bot_id)
        self._directory, self._bot_id, self._peers = directory, bot_id, frozenset(peers)
        self._executor = executor

    def _allowed(self, chat: ChatRef) -> bool:
        return (chat.platform == "vk" and chat.bot_id == self._bot_id
                and chat.peer_kind == "conversation" and chat.native_peer_id is not None
                and chat.native_peer_id > CHAT_BASE and chat.native_peer_id in self._peers)

    async def apply(
        self, claim: InboxClaim, chat: ChatRef, name: str, args: object, *,
        expected_org: int | None,
    ) -> tuple[str, ...]:
        """Consume a parsed command; commit any reply in the same transaction as the change."""
        actor_id = claim.event.native_author_id
        if (name not in COMMANDS or not self._allowed(chat) or not _check_message(claim, chat)
                or not is_human(actor_id) or name in _OFF and args is not None
                or name in _ON and args is not None and (
                    type(args) is not int or not MIN_DURATION <= args <= MAX_DURATION
                )):
            return ()
        minimum = Access.MODERATOR if name in {"ro", "rooff"} else Access.ADMIN
        access = await self._directory.conversation_access(chat, UserRef("vk", actor_id))
        def granted() -> bool:
            if expected_org is None or self._executor is None:
                return False
            if name == "ro":
                return self._executor.supports_mute(chat, expected_org)
            return name == "kickall" and self._executor.supports_raid(chat, expected_org)

        ready = access >= minimum and granted() and await self._notice_permission(chat)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return
            staff_ok = access != Access.MODERATOR or conn.execute(
                "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
                "AND role = 'moderator'", (chat.chat_id, actor_id),
            ).fetchone() is not None
            if access < minimum or not staff_ok:
                text = ru.ADMIN_ONLY
            elif name in _ON:
                if not granted():
                    text = EFFECT_DISABLED
                elif not ready:
                    text = "Не удалось подтвердить права сообщества бота в беседе VK."
                elif not join_stream_intact(conn, self._bot_id):
                    text = STREAM_UNAVAILABLE
                else:
                    kind = _ON[name]
                    duration = 3600 if kind == "raid" and args is None else args
                    active = active_mode(conn, now, chat, expected_org, kind)
                    if kind == "ro" and active is not None:
                        text = template(texts.RO_ALREADY)
                    else:
                        self._activate(conn, now, chat, expected_org, kind, actor_id,
                                       duration, preserve_count=active is not None)
                        if kind == "ro":
                            text = "🔒 Режим тишины включён"
                            if duration is not None:
                                until = format_until(int(now) + duration)
                                text = f"🔒 Режим тишины действует\n⏱ До {until}."
                            text += ("\nВ VK бот удаляет наблюдаемые сообщения участников "
                                     "после публикации. "
                                     "Права беседы VK не изменены.\nОткрыть чат: /rooff.")
                        else:
                            msg = texts.RAID_EXTENDED if active is not None else texts.RAID_ON
                            text = template(msg.replace(
                                "Бот исключает новых участников, кроме администраторов "
                                "и тех, кого они добавили.",
                                "В VK бот исключает только участников "
                                "с подтверждённым входом по ссылке.",
                            ).format(until=format_until(int(now) + duration)))
            else:
                kind = _OFF[name]
                removed = conn.execute(
                    "DELETE FROM lockdowns WHERE platform = 'vk' AND chat_id = ? AND kind = ? "
                    "RETURNING kicked", (chat.chat_id, kind),
                ).fetchone()
                text = ((texts.RAID_NOT_ACTIVE if kind == "raid" else "Режим тишины не включён.")
                        if removed is None else _ended(kind, removed["kicked"], expired=False))
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (text,)):
                raise RuntimeError("VK local mode command lost its inbox fence")

        await self._run(write)
        return ()

    @staticmethod
    def _activate(conn, now, chat, org, kind, actor, duration, *, preserve_count=False) -> None:
        since = int(now)
        conn.execute(
            '''INSERT INTO lockdowns(platform, chat_id, kind, "until", created_at, created_by)
               VALUES ('vk', ?, ?, ?, ?, ?)
               ON CONFLICT(platform, chat_id, kind) DO UPDATE SET "until"=excluded."until",
                  created_at=excluded.created_at, created_by=excluded.created_by,
                  kicked=CASE WHEN ? THEN lockdowns.kicked ELSE 0 END''',
            (chat.chat_id, kind, since + duration if duration is not None else None, since, actor,
             preserve_count),
        )
        conn.execute(
            """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, verdict, score,
                                  findings_json, action, rule_id, created_at)
               VALUES ('vk', ?, ?, ?, ?, 'allow', 0, '[]', ?, 'manual', ?)""",
            (chat.bot_id, chat.chat_id, org, actor, f"lockdown:{kind}_started", since),
        )

    async def read_only_activation(self, claim: InboxClaim, chat: ChatRef, org: int) -> int | None:
        event = claim.event
        if (not self._allowed(chat) or not _check_message(claim, chat)
                or not isinstance(event, IncomingMessage) or not is_human(event.native_author_id)
                or self._executor is None or not self._executor.supports_mute(chat, org)
                or type(event.occurred_at) is not int or event.occurred_at > claim.received_at):
            return None

        def read(conn: sqlite3.Connection, now: float) -> int | None:
            if now >= event.occurred_at + REPLY_TTL:
                return None
            mode = active_mode(conn, now, chat, org, "ro")
            if mode is None or mode["created_at"] >= event.occurred_at:
                return None
            return mode["id"]

        return await self._run(read, write=False)

    async def raid_join(self, claim: InboxClaim, chat: ChatRef, event: MemberChange) -> bool:
        """Direct invites stay excluded until there is independent adder provenance."""
        if (event is not claim.event or not self._allowed(chat)
                or claim.peer_id != chat.native_peer_id
                or not matches_event(event, chat, claim.group_id)
                or event.action != "chat_invite_user_by_link" or not is_human(event.member_id)
                or type(event.occurred_at) is not int
                or not claim.received_at - REPLY_TTL < event.occurred_at <= claim.received_at
                or self._executor is None):
            return False
        target = UserRef("vk", event.member_id)
        deadline = event.occurred_at + REPLY_TTL

        def candidate(conn: sqlite3.Connection, now: float) -> tuple[int, int] | None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] is None or now >= deadline
                    or not self._executor.supports_raid(chat, row["org_id"])
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return None
            org = row["org_id"]
            mode = active_mode(conn, now, chat, org, "raid")
            if (mode is None or mode["created_at"] >= event.occurred_at
                    or active_ban(conn, now, chat, org, target.user_id)):
                return None
            if conn.execute(
                "SELECT 1 FROM whitelist WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
                (chat.chat_id, target.user_id),
            ).fetchone() is not None:
                return None
            return org, mode["id"]

        scope = await self._run(candidate, write=False)
        if scope is None or not await self._directory.verify_join(event, chat):
            return False
        if await self._directory.guard_target(chat, target, kick=True) is not Guard.ALLOWED:
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if candidate(conn, now) != scope or not SQLiteInbox.finish_in_transaction(
                conn, now, claim,
            ):
                return False
            org, mode_event_id = scope
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, message_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'allow', 0, '[]', 'raid:join_pending',
                           'manual', ?) RETURNING id""",
                (chat.bot_id, chat.chat_id, org, target.user_id, event.cmid, event.occurred_at),
            ).fetchone()[0]
            intent = SanctionIntent(
                claim.delivery_key, chat, org, target, audit=(event_id, "raid_join"),
                mode_event_id=mode_event_id,
            )
            intent.persist(conn, now, deadline=deadline)
            return True

        return await self._run(write)

    async def _notice_permission(self, chat: ChatRef) -> bool:
        if not self._allowed(chat):
            return False
        try:
            member = await asyncio.wait_for(
                self._directory.member(chat, UserRef("vk", -self._bot_id)), _PERMISSION_BUDGET,
            )
        except (TimeoutError, VkError):
            return False
        return (member is not None and member.user_id == -self._bot_id
                and member.admin is True and not member.is_message_request)

    async def expire_due(
        self, *, notify: bool = False, limit: int = 16, silent_through: float | None = None,
    ) -> int:
        """One bot-scoped batch. Startup is silent; periodic callers may request notices."""
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("Invalid VK local mode expiry limit")

        def load(conn: sqlite3.Connection, now: float) -> list[sqlite3.Row]:
            return conn.execute(
                '''SELECT l.chat_id, l.kind, l."until", l.created_at,
                          c.native_peer_id, c.org_id, c.enabled
                   FROM lockdowns l JOIN chats c USING (platform, chat_id)
                   WHERE l.platform = 'vk' AND c.bot_id = ? AND c.peer_kind = 'conversation'
                     AND l."until" <= ?
                   ORDER BY l."until", l.rowid LIMIT ?''', (self._bot_id, now, limit),
            ).fetchall()

        rows = await self._run(load, write=False)
        candidates = [(ChatRef("vk", row["chat_id"], self._bot_id, row["native_peer_id"],
                               "conversation"), row) for row in rows]
        def notice_due(candidate: sqlite3.Row) -> bool:
            return notify and (silent_through is None or candidate["until"] > silent_through)

        checked = {chat for chat, row in candidates
                   if notice_due(row) and row["enabled"] and self._allowed(chat)}
        permissions = set()
        if checked:
            chats = tuple(checked)
            results = await asyncio.gather(*(self._notice_permission(chat) for chat in chats))
            permissions = {chat for chat, ok in zip(chats, results, strict=True) if ok}

        def expire(conn: sqlite3.Connection, now: float) -> int:
            count = 0
            for chat, candidate in candidates:
                peer = chat.native_peer_id
                kind, org = candidate["kind"], candidate["org_id"]
                row = conn.execute(
                    "SELECT enabled FROM chats WHERE platform = 'vk' AND chat_id = ? "
                    "AND bot_id = ? AND native_peer_id = ? AND peer_kind = 'conversation' "
                    "AND org_id IS ?", (chat.chat_id, self._bot_id, peer, org),
                ).fetchone()
                if row is None:
                    continue
                removed = conn.execute(
                    '''DELETE FROM lockdowns WHERE platform = 'vk' AND chat_id = ?
                       AND kind = ? AND "until" = ? AND created_at = ? AND "until" <= ?
                       RETURNING kicked''',
                    (chat.chat_id, kind, candidate["until"], candidate["created_at"], now),
                ).fetchone()
                if removed is None:
                    continue
                count += 1
                if not (notice_due(candidate) and row["enabled"] and chat in permissions):
                    continue
                key = f"{_NOTICE_PREFIX}{chat.chat_id}:{org}:{uuid4().hex}"
                text = _ended(kind, removed["kicked"], expired=True)
                SQLiteOperations.put_in_transaction(
                    conn, now, self._bot_id, key, peer_id=peer, method="messages.send",
                    params={"peer_ids": [peer], "message": text, "dont_parse_links": 1,
                            "disable_mentions": 1},
                    deadline=now + REPLY_TTL, max_attempts=1,
                )
            return count

        return await self._run(expire) if candidates else 0

    @staticmethod
    def is_expiry_notice(operation: Operation) -> bool:
        return operation.operation_key.startswith(_NOTICE_PREFIX)

    def notice_context(self, operation: Operation) -> tuple[ChatRef, int | None] | None:
        if (operation.group_id != self._bot_id or operation.method != "messages.send"
                or not self.is_expiry_notice(operation)):
            return None
        try:
            chat_id, org_id, _ = operation.operation_key[len(_NOTICE_PREFIX):].split(":")
            org = None if org_id == "None" else int(org_id)
            chat = ChatRef("vk", int(chat_id), self._bot_id, operation.peer_id, "conversation")
        except ValueError:
            return None
        return (chat, org) if self._allowed(chat) else None

    def notice_in_scope(self, conn: sqlite3.Connection, now: float, operation: Operation) -> bool:
        context = self.notice_context(operation)
        if context is None or now >= operation.deadline:
            return False
        chat, org = context
        row = _chat(conn, chat)
        return row is not None and row["org_id"] == org

    async def authorize_notice(self, operation: Operation) -> bool:
        """Probe current bot rights without holding the SQLite write lock."""
        context = self.notice_context(operation)
        if context is None:
            return False
        chat, _ = context

        def current(conn: sqlite3.Connection, now: float) -> bool:
            return self.notice_in_scope(conn, now, operation)

        return (await self._run(current, write=False) and await self._notice_permission(chat)
                and await self._run(current, write=False))
