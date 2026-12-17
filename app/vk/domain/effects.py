"""Capability-gated sanctions over the shared, fenced VK operation journal."""

from __future__ import annotations

import json
import random
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from html import escape
from typing import Literal

import aiosqlite

from app.db.contract.models import Chat
from app.db.vk_storage.moderation import active_mute, protected_original, reset_warnings
from app.db.vk_storage.operations import (
    Operation,
    OperationClaim,
    OperationStatus,
    SQLiteOperations,
)
from app.db.vk_storage.operations import operation_key as make_key
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopedStore, ScopeError, UserRef
from app.services.strikes import format_duration
from app.texts import ru
from app.vk.transport.errors import (
    VkApiError,
    VkAuthError,
    VkBatchError,
    VkError,
    VkFatalError,
    VkTransientError,
    VkUnknownOutcome,
)
from app.vk.transport.events import CHAT_BASE

from .feed_grants import FeedGrantObserver
from .membership import Directory, Guard, MethodClient, is_human
from .presentation import actor_name, reason_clause, template

_DELETE = "messages.delete"
_KICK = "messages.removeChatUser"
_PIN = "messages.pin"
_UNPIN = "messages.unpin"
SANCTION_METHODS = (_DELETE, _KICK, _PIN, _UNPIN)
_BACKOFF = {6: 2, 9: 16, 29: 61, 984: 16}
_DENIED = frozenset({5, 7, 14, 15, 27, 917, 924, 925, 936, 945, 946, 983, 1017})
_NOT_FOUND = frozenset({927, 935})
_JOURNAL_WINDOW = 120
_KEY_PREFIX = "vk-sanction-v1"
_DIGEST = re.compile(r"[a-f0-9]{64}").fullmatch
_LINKS = {
    "auto_delete": (_DELETE, "auto:delete"),
    "mute_delete": (_DELETE, "mute:delete"),
    "ro_delete": (_DELETE, "ro:delete"),
    "manual_kick": (_KICK, "manual:kick"),
    "manual_ban": (_KICK, "manual:ban"),
    "manual_dm": (_DELETE, "manual:dm"),
    "manual_dm_command": (_DELETE, "manual:dm_command"),
    "manual_pin": (_PIN, "manual:pin"),
    "manual_unpin": (_UNPIN, "manual:unpin"),
    "review_delete": (_DELETE, "manual:delete"),
    "review_kick": (_KICK, "manual:kick"),
    "review_ban": (_KICK, "manual:ban"),
    "ban_rejoin": (_KICK, "ban:rejoin"),
    "raid_join": (_KICK, "raid:join"),
    "warn_kick": (_KICK, "warn_limit:kick"),
    "warn_ban": (_KICK, "warn_limit:ban"),
}
_LIMIT_LINKS = frozenset({"warn_kick", "warn_ban"})
_BAN_LINKS = frozenset({"manual_ban", "review_ban", "warn_ban"})
_AUTOMATIC_LINKS = {"auto_delete", "mute_delete", "ro_delete", "ban_rejoin", "raid_join"}
DM_RESULT_PREFIX = "vk-dm-result-v1:"
MANUAL_RESULT_PREFIX = "vk-manual-result-v1:"
_DM_LINKS = frozenset({"manual_dm", "manual_dm_command"})
_UNPIN_LINKS = frozenset({"manual_unpin"})
_MESSAGE_ADMIN_LINKS = _DM_LINKS | {"manual_pin"} | _UNPIN_LINKS
_MANUAL_RESULTS = {"manual_kick", "manual_ban", "manual_pin"} | _UNPIN_LINKS
_DM_RESULT_GRACE = 15


class EffectStatus(StrEnum):
    QUEUED = "queued"
    APPLIED = "applied"
    UNSUPPORTED = "unsupported"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    RETRYABLE = "retryable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class EffectCapabilities:
    """Explicit pilot grants for exactly one chat; observations do not grant them."""

    delete_for_all: bool = False
    kick: bool = False
    full_message_stream: bool = False
    verified_join_stream: bool = False
    raid_kick: bool = False
    pin: bool = False
    pin_org_id: int | None = None
    feed_actions: frozenset[str] = frozenset()
    feed_org_id: int | None = None
    org_id: int | None = None  # Explicit scope for CLI grants, including queued effects.
    unpin: bool = False


@dataclass(frozen=True, slots=True)
class SanctionIntent:
    """Trusted, replayable source context; do not reconstruct it from callback JSON."""

    source_id: str = field(repr=False)
    chat: ChatRef
    org_id: int
    target: UserRef
    actor: UserRef | None = None
    message: MessageRef | None = None  # None selects removeChatUser on the wire.
    automatic_mode: str | None = None
    audit: tuple[int, str] | None = None
    ban_until: int | None = None  # 0 denotes indefinite; None is not a ban.
    ban_id: int | None = None  # Exact active policy for a rejoin.
    mode_event_id: int | None = None  # Exact activation, not just a current mode of the same kind.
    command_cmid: int | None = None  # Optional follow-up deletion after a confirmed /dm.
    warning_id: int | None = None  # Exact active warning authorizing asynchronous escalation.
    _source_digest: str | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source_id, str) or not 1 <= len(self.source_id) <= 256
            or not self.source_id.isprintable()
            or self.chat.platform != "vk" or self.chat.peer_kind != "conversation"
            or self.chat.native_peer_id is None or self.chat.native_peer_id <= CHAT_BASE
            or type(self.org_id) is not int or not 0 < self.org_id < 2**63
            or self.target.platform != "vk" or not is_human(self.target.user_id)
            or self.actor is not None and (
                self.actor.platform != "vk" or not is_human(self.actor.user_id)
            )
            or self.message is not None and self.message.chat != self.chat
            or self.actor is None and (
                 not (self.rejoin or self.raid or self.warning_id is not None)
                 and (self.message is None or (
                    self.automatic_mode not in {"auto", "review"}
                    and not (self.mute and self.automatic_mode == "off") and not self.read_only
                ))
            )
            or self.actor is not None and self.automatic_mode is not None
            or self.audit is not None and (
                type(self.audit[0]) is not int or not 0 < self.audit[0] < 2**63
                or self.audit[1] not in _LINKS or _LINKS[self.audit[1]][0] != self.method
                 or self.audit[1] not in _LIMIT_LINKS
                 and (self.audit[1] in _AUTOMATIC_LINKS) != (self.actor is None)
            )
            or self.rejoin and self.automatic_mode is not None
            or self.rejoin != (self.ban_id is not None)
            or self.rejoin and (type(self.ban_id) is not int or not 0 < self.ban_id < 2**63)
            or self.is_ban != (self.ban_until is not None)
            or self.is_ban and (type(self.ban_until) is not int or not 0 <= self.ban_until < 2**63)
            or (self.read_only or self.raid) != (self.mode_event_id is not None)
            or self.mode_event_id is not None and (
                self.automatic_mode is not None or type(self.mode_event_id) is not int
                or not 0 < self.mode_event_id < 2**63
            )
            or self.command_cmid is not None and (
                self.purpose != "manual_dm" or type(self.command_cmid) is not int
                or not 0 < self.command_cmid < 2**63 or self.command_cmid == self.message.message_id
            )
            or self.purpose == "manual_dm_command" and self.actor != self.target
              or self.purpose == "manual_pin" and self.message is None
              or self.purpose in _UNPIN_LINKS and (
                  self.message is not None or self.target != self.actor
              )
             or (self.warning_id is not None) != (self.purpose in _LIMIT_LINKS)
             or self.warning_id is not None and (
                 type(self.warning_id) is not int or not 0 < self.warning_id < 2**63
                 or self.actor is None and self.automatic_mode != "auto"
                 and not (self.automatic_mode == "review" and self.is_ban)
             )
        ):
            raise ScopeError("Invalid VK sanction scope")

    @property
    def method(self) -> str:
        if self.purpose == "manual_pin":
            return _PIN
        if self.purpose in _UNPIN_LINKS:
            return _UNPIN
        return _DELETE if self.message is not None else _KICK

    @property
    def purpose(self) -> str | None:
        return self.audit[1] if self.audit is not None else None

    @property
    def mute(self) -> bool:
        return self.audit is not None and self.audit[1] == "mute_delete"

    @property
    def is_ban(self) -> bool:
        return self.audit is not None and self.audit[1] in _BAN_LINKS

    @property
    def read_only(self) -> bool:
        return self.audit is not None and self.audit[1] == "ro_delete"

    @property
    def raid(self) -> bool:
        return self.audit is not None and self.audit[1] == "raid_join"

    @property
    def rejoin(self) -> bool:
        return self.audit is not None and self.audit[1] == "ban_rejoin"

    @property
    def key(self) -> str:
        # The key doubles as versioned, server-written recovery context. Never
        # store raw delivery identifiers, free text or access keys here.
        digest = self._source_digest or make_key("vk-sanction-source", self.source_id, "", "")
        actor = self.actor.user_id if self.actor else 0
        cmid = self.message.message_id if self.message else 0
        link = f"{self.audit[0]}:{self.audit[1]}:" if self.audit is not None else ""
        mode = (f"b{self.ban_until}" if self.is_ban else f"r{self.ban_id}" if self.rejoin
                 else f"l{self.mode_event_id}" if self.mode_event_id is not None
                 else f"d{self.command_cmid}" if self.command_cmid is not None
                  else self.automatic_mode or "-")
        if self.warning_id is not None:
            mode = f"{mode}~{self.warning_id}~{self.automatic_mode or '-'}"
        return (
            f"{_KEY_PREFIX}:{self.chat.bot_id}:{self.chat.native_peer_id}:{self.chat.chat_id}:"
            f"{self.org_id}:{actor}:{self.target.user_id}:{cmid}:{mode}:"
            f"{link}{digest}"
        )

    @classmethod
    def recover(cls, op: Operation) -> SanctionIntent | None:
        """Accept only a canonical context from the local operation journal."""
        key = op.operation_key
        if len(key) > 256:
            return None
        fields = key.split(":")
        if len(fields) not in {10, 12} or fields[0] != _KEY_PREFIX or not _DIGEST(fields[-1]):
            return None
        try:
            bot, peer, chat_id, org, actor, target, cmid = map(int, fields[1:8])
            if bot != op.group_id or peer != op.peer_id:
                return None
            chat = ChatRef("vk", chat_id, bot_id=bot, native_peer_id=peer, peer_kind="conversation")
            mode = fields[8]
            warning_id = None
            automatic_mode = None
            if "~" in mode:
                mode, warning, code = mode.split("~")
                warning_id = int(warning)
                automatic_mode = None if code == "-" else code
            intent = cls(
                fields[-1], chat, org, UserRef("vk", target),
                UserRef("vk", actor) if actor else None,
                MessageRef(chat, cmid) if cmid else None,
                 automatic_mode if warning_id is not None else
                 None if mode == "-" or mode.startswith(("b", "r", "l", "d")) and mode != "review"
                else mode,
                (int(fields[9]), fields[10]) if len(fields) == 12 else None,
                int(mode[1:]) if mode.startswith("b") else None,
                int(mode[1:]) if mode.startswith("r") and mode != "review" else None,
                int(mode[1:]) if mode.startswith("l") else None,
                int(mode[1:]) if mode.startswith("d") else None,
                warning_id,
            )
        except (TypeError, ValueError):
            return None
        object.__setattr__(intent, "_source_digest", fields[-1])
        return intent if op.method == intent.method and key == intent.key else None

    @property
    def params(self) -> dict:
        peer = self.chat.native_peer_id
        if self.purpose == "manual_pin":
            return {"peer_id": peer, "conversation_message_id": self.message.message_id}
        if self.purpose in _UNPIN_LINKS:
            return {"peer_id": peer}
        if self.message is not None:
            return {"peer_id": peer, "cmids": [self.message.message_id], "delete_for_all": 1}
        return {"chat_id": peer - CHAT_BASE, "member_id": self.target.user_id}

    def persist(self, conn: sqlite3.Connection, now: float, *, deadline: float) -> Operation:
        """Write trusted context with a local transition, inside its write transaction."""
        return SQLiteOperations.put_in_transaction(
            conn, now, self.chat.bot_id, self.key, peer_id=self.chat.native_peer_id,
            method=self.method, params=self.params, deadline=min(deadline, now + _JOURNAL_WINDOW),
        )

    def update_audit(self, conn: sqlite3.Connection, operation: Operation) -> None:
        if self.audit is None:
            return
        event_id, purpose = self.audit
        base = _LINKS[purpose][1]
        status = operation.status
        tag = base if status is OperationStatus.SUCCEEDED else f"{base}_{status.value}"
        first_dm_result = purpose in _DM_LINKS and conn.execute(
            "SELECT 1 FROM events WHERE id = ? AND action = ?", (event_id, f"{base}_pending"),
        ).fetchone() is not None
        first_manual_result = purpose in _MANUAL_RESULTS and conn.execute(
            "SELECT 1 FROM events WHERE id = ? AND action = ?", (event_id, f"{base}_pending"),
        ).fetchone() is not None
        if self.is_ban and status is OperationStatus.SUCCEEDED:
            stamp = operation.finished_at
            if stamp is None or not _durable_scope(conn, stamp, self):
                tag = f"{base}_kick_only"
            else:
                reason = (self._reason(conn) if purpose == "manual_ban" else "")
                conn.execute(
                    """INSERT INTO punishments(platform, chat_id, org_id, user_id, kind, source,
                                                moderator_id, reason, event_id, created_at,
                                                "until", effect)
                        VALUES ('vk', ?, ?, ?, 'ban', ?, ?, ?, ?, ?, ?, 'emulated')""",
                     (self.chat.chat_id, self.org_id, self.target.user_id,
                      "manual" if self.actor else "auto",
                      self.actor.user_id if self.actor else None,
                       "warn_limit" if self.warning_id is not None else reason or "manual",
                       event_id, int(stamp), self.ban_until or None),
                 )
        if (purpose == "warn_kick" and status is OperationStatus.SUCCEEDED
                and operation.finished_at is not None
                and _durable_scope(conn, operation.finished_at, self)):
            reset_warnings(conn, operation.finished_at, self.chat, self.org_id,
                           self.target.user_id, self.warning_id)
        changed = conn.execute(
            "UPDATE events SET action = ? WHERE platform = 'vk' AND bot_id = ? AND chat_id = ? "
            "AND org_id = ? AND id = ? AND user_id = ? AND action IN (?, ?)",
            (tag, self.chat.bot_id, self.chat.chat_id, self.org_id, event_id, self.target.user_id,
             f"{base}_pending", f"{base}_unknown"),
        ).rowcount
        if (self.raid and changed and status is OperationStatus.SUCCEEDED
                and operation.finished_at is not None):
            mode = active_mode(conn, operation.finished_at, self.chat, self.org_id, "raid")
            if mode is not None and mode["id"] == self.mode_event_id:
                conn.execute(
                    "UPDATE lockdowns SET kicked = kicked + 1 "
                    "WHERE platform = 'vk' AND chat_id = ? AND kind = 'raid'",
                    (self.chat.chat_id,),
                )
        if changed and first_dm_result:
            self._finish_dm(conn, operation, cleanup=purpose == "manual_dm_command")
        if changed and first_manual_result:
            self._finish_manual(conn, operation, tag)

    def _reason(self, conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT text FROM incident_texts WHERE platform = 'vk' "
            "AND event_id = ? AND chat_id = ?",
            (self.audit[0], self.chat.chat_id),
        ).fetchone()
        return row[0] if row else ""

    def _finish_manual(self, conn: sqlite3.Connection, op: Operation, tag: str) -> None:
        now = op.finished_at
        if (now is None or now >= op.deadline + _DM_RESULT_GRACE
                or not _dm_scope(conn, self.chat, self.org_id)):
            return
        purpose = self.purpose
        if op.status is OperationStatus.SUCCEEDED:
            who = escape(actor_name(conn, self.chat, self.target.user_id))
            reason = reason_clause(escape(self._reason(conn))) if purpose in {
                "manual_kick", "manual_ban",
            } else ""
            if purpose == "manual_pin":
                text = "📌 <b>Сообщение закреплено</b>. Уведомлениями управляет VK."
            elif purpose in _UNPIN_LINKS:
                text = ru.UNPIN_LAST_DONE
            elif purpose == "manual_kick":
                text = ru.MANUAL_KICKED.format(who=who, reason=reason)
            elif tag.endswith("_kick_only"):
                text = f"⚠️ {who} исключён из чата, но локальная блокировка не сохранена."
            else:
                ban = conn.execute(
                    'SELECT "until" FROM punishments WHERE platform = \'vk\' AND event_id = ?',
                    (self.audit[0],),
                ).fetchone()
                seconds = ban[0] - int(now) if ban and ban[0] else 0
                text = ru.MANUAL_BANNED.format(
                    who=who, duration=format_duration(seconds), reason=reason,
                )
                text += "\nБлокировка локальная: бот исключает при подтверждённом повторном входе."
        elif op.status is OperationStatus.UNKNOWN:
            text = "VK не подтвердил результат. Проверьте состояние беседы перед повтором команды."
        elif purpose == "manual_pin" or purpose in _UNPIN_LINKS:
            text = ru.PIN_FAILED
        else:
            text = ru.MANUAL_TG_NO_RIGHTS.replace("Telegram", "VK")
        key = f"{MANUAL_RESULT_PREFIX}{self.chat.chat_id}:{self.org_id}:{self.audit[0]}"
        SQLiteOperations.put_in_transaction(
            conn, now, op.group_id, key,
            peer_id=op.peer_id, method="messages.send", deadline=op.deadline + _DM_RESULT_GRACE,
            params={"peer_id": op.peer_id, "message": template(text),
                    "dont_parse_links": 1, "disable_mentions": 1}, max_attempts=1,
        )

    def _finish_dm(self, conn: sqlite3.Connection, op: Operation, *, cleanup: bool) -> None:
        now = op.finished_at
        if (now is None or now >= op.deadline + _DM_RESULT_GRACE
                or not _dm_scope(conn, self.chat, self.org_id)):
            return
        key = f"{DM_RESULT_PREFIX}{self.chat.chat_id}:{self.org_id}:{self.audit[0]}"
        # Called only for the first terminal result; reconciliation only changes the audit.
        confirmed = op.status is OperationStatus.SUCCEEDED
        unknown = op.status is OperationStatus.UNKNOWN
        if confirmed and self.command_cmid is not None and now < op.deadline:
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, message_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'allow', 0, '[]', 'manual:dm_command_pending',
                           'manual', ?) RETURNING id""",
                (self.chat.bot_id, self.chat.chat_id, self.org_id, self.actor.user_id,
                 self.command_cmid, int(now)),
            ).fetchone()[0]
            SanctionIntent(
                op.operation_key, self.chat, self.org_id, self.actor, actor=self.actor,
                message=MessageRef(self.chat, self.command_cmid),
                audit=(event_id, "manual_dm_command"),
            ).persist(conn, now, deadline=op.deadline)
            return
        if cleanup:
            tail = ("Команда тоже удалена." if confirmed else "Удаление команды не подтверждено."
                    if unknown else "Команда не удалена ботом.")
            text = f"Сообщение из ответа удалено. {tail}"
        elif confirmed:
            text = "Сообщение из ответа удалено. Удаление команды не подтверждено."
        elif unknown:
            text = "Не удалось подтвердить удаление сообщения из ответа. Команда не удалялась."
        else:
            text = "Бот не удалил сообщение из ответа. Удаление команды не выполнялось."
        SQLiteOperations.put_in_transaction(
            conn, now, op.group_id, key, peer_id=op.peer_id,
            method="messages.send", params={"peer_id": op.peer_id, "message": text,
                                            "dont_parse_links": 1, "disable_mentions": 1},
            deadline=op.deadline + _DM_RESULT_GRACE, max_attempts=1,
        )


def _dm_scope(conn: sqlite3.Connection, chat: ChatRef, org_id: int) -> bool:
    return conn.execute(
        """SELECT 1 FROM chats WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
           AND native_peer_id = ? AND org_id = ? AND peer_kind = 'conversation' AND enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id, org_id),
    ).fetchone() is not None


def dm_result_in_scope(conn: sqlite3.Connection, now: float, op: Operation) -> bool:
    prefix = next((p for p in (DM_RESULT_PREFIX, MANUAL_RESULT_PREFIX)
                   if op.operation_key.startswith(p)), None)
    if op.method != "messages.send" or now >= op.deadline or prefix is None:
        return False
    try:
        chat_id, org_id, event_id = map(int, op.operation_key[len(prefix):].split(":"))
        chat = ChatRef("vk", chat_id, op.group_id, op.peer_id, "conversation")
    except ValueError:
        return False
    return 0 < org_id < 2**63 and 0 < event_id < 2**63 and _dm_scope(conn, chat, org_id)


def update_sanction_audit(conn: sqlite3.Connection, operation: Operation) -> None:
    if operation.method in SANCTION_METHODS:
        intent = SanctionIntent.recover(operation)
        if intent is not None:
            intent.update_audit(conn, operation)


@dataclass(frozen=True, slots=True)
class EffectResult:
    status: EffectStatus
    intent: SanctionIntent | None = field(default=None, repr=False)
    effect: Literal["native"] = "native"


class SanctionExecutor:
    """Enqueue scoped requests and dispatch only an exactly matching external claim.

    The queue owner routes claims. This class never claims the next row itself
    and never begins/releases a different worker's method.
    """

    def __init__(
        self, client: MethodClient, store: ScopedStore, operations: SQLiteOperations, *,
        directory: Directory | None = None,
        capabilities: Callable[[ChatRef], EffectCapabilities] | None = None,
        panel_grants: FeedGrantObserver | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._store = store
        self._operations = operations
        self._directory = directory or Directory(client, store, clock=clock)
        self._capabilities = capabilities
        self._panel_grants = panel_grants
        self._clock = clock

    def _caps(self, chat: ChatRef, org_id: int | None) -> EffectCapabilities:
        if (self._capabilities is None or chat.platform != "vk" or chat.peer_kind != "conversation"
                or chat.bot_id != self._store.bot_id):
            return EffectCapabilities()
        caps = self._capabilities(chat)
        return caps if caps.org_id is None or caps.org_id == org_id else EffectCapabilities()

    def _enabled(
        self, chat: ChatRef, *, deletes: bool, automatic: bool, org_id: int | None,
    ) -> bool:
        caps = self._caps(chat, org_id)
        return (caps.delete_for_all if deletes else caps.kick) is True and (
            not automatic or caps.full_message_stream is True
        )

    def supports(self, intent: SanctionIntent) -> bool:
        if intent.purpose == "manual_pin":
            return self.supports_pin(intent.chat, intent.org_id)
        if intent.purpose in _UNPIN_LINKS:
            return self.supports_pin(intent.chat, intent.org_id, unpin=True)
        if intent.is_ban or intent.rejoin:
            return self.supports_ban(intent.chat, intent.org_id)
        if intent.raid:
            return self.supports_raid(intent.chat, intent.org_id)
        return self.supports_action(
            intent.chat, deletes=intent.message is not None, automatic=intent.actor is None,
            org_id=intent.org_id,
        )

    def supports_action(
        self, chat: ChatRef, *, deletes: bool, automatic: bool = False, org_id: int | None = None,
    ) -> bool:
        return self._enabled(chat, deletes=deletes, automatic=automatic, org_id=org_id)

    def supports_mute(self, chat: ChatRef, org_id: int | None = None) -> bool:
        return self.supports_action(chat, deletes=True, automatic=True, org_id=org_id)

    @property
    def panel_punishments(self) -> bool:
        return self._panel_grants is not None

    def supports_panel_punishment(
        self, conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int, kind: str,
    ) -> bool:
        return (self._panel_grants is not None and chat.bot_id == self._store.bot_id
                and kind in {"mute", "ban"}
                and self._panel_grants.allows_in_transaction(conn, now, chat, org_id, kind))

    def supports_pin(self, chat: ChatRef, org_id: int, *, unpin: bool = False) -> bool:
        caps = self._caps(chat, org_id)
        return (caps.unpin if unpin else caps.pin) is True and caps.pin_org_id == org_id

    def supports_ban(self, chat: ChatRef, org_id: int | None = None) -> bool:
        return (self.supports_action(chat, deletes=False, org_id=org_id)
                and self.supports_join_stream(chat, org_id))

    def supports_join_stream(self, chat: ChatRef, org_id: int | None = None) -> bool:
        return self._caps(chat, org_id).verified_join_stream is True

    def supports_raid(self, chat: ChatRef, org_id: int | None = None) -> bool:
        caps = self._caps(chat, org_id)
        return self.supports_ban(chat, org_id) and caps.raid_kick and caps.full_message_stream

    async def enqueue_delete(
        self, message: MessageRef, target: UserRef, *, source_id: str, actor: UserRef | None = None,
        expected_org_id: int | None = None, expected_mode: str | None = None,
    ) -> EffectResult:
        return await self._enqueue(
            message.chat, target, source_id, actor, message, expected_org_id, expected_mode,
        )

    async def enqueue_kick(
        self, chat: ChatRef, target: UserRef, *, source_id: str, actor: UserRef,
        expected_org_id: int | None = None,
    ) -> EffectResult:
        if actor is None:
            return EffectResult(EffectStatus.DENIED)
        return await self._enqueue(chat, target, source_id, actor, None, expected_org_id, None)

    async def _enqueue(
        self, chat: ChatRef, target: UserRef, source_id: str, actor: UserRef | None,
        message: MessageRef | None, expected_org_id: int | None, expected_mode: str | None,
    ) -> EffectResult:
        try:
            current = await self._store.get_chat(chat)
            if (
                current is None or not current.enabled or not current.org_id
                or expected_org_id is not None and current.org_id != expected_org_id
                or expected_mode is not None and current.mode != expected_mode
            ):
                return EffectResult(EffectStatus.DENIED)
            mode = current.mode if actor is None else None
            if mode not in {None, "auto", "review"}:
                return EffectResult(EffectStatus.DENIED)
            intent = SanctionIntent(source_id, chat, current.org_id, target, actor, message, mode)
        except ScopeError:
            return EffectResult(EffectStatus.DENIED)
        except aiosqlite.Error:
            return EffectResult(EffectStatus.RETRYABLE)
        if not self.supports(intent):
            return EffectResult(EffectStatus.UNSUPPORTED)
        operation = await self._operations.put(
            self._store.bot_id, intent.key, peer_id=chat.native_peer_id, method=intent.method,
            params=intent.params, deadline=self._clock() + _JOURNAL_WINDOW,
        )
        status = {
            OperationStatus.SUCCEEDED: EffectStatus.APPLIED,
            OperationStatus.FAILED: EffectStatus.DENIED,
            OperationStatus.UNKNOWN: EffectStatus.UNKNOWN,
            OperationStatus.RUNNING: EffectStatus.UNKNOWN,
        }.get(operation.status, EffectStatus.QUEUED)
        return EffectResult(status, intent)

    async def _guard(
        self, intent: SanctionIntent, *, original: list[dict] | None = None,
        panel: bool = False,
    ) -> EffectStatus | None:
        try:
            current = await self._store.get_chat(intent.chat)
        except ScopeError:
            return EffectStatus.DENIED
        if not _current_scope(current, intent):
            return EffectStatus.DENIED
        if (intent.message is None and intent.actor is None
                and not (intent.rejoin or intent.raid or intent.warning_id)):
            return EffectStatus.UNSUPPORTED
        if not panel and not self.supports(intent):
            return EffectStatus.UNSUPPORTED
        if intent.message is not None:
            # A normalized reply or a command parameter cannot attest the stored author.
            try:
                payload = await self._client.call("messages.getByConversationMessageId", {
                    "peer_id": intent.chat.native_peer_id,
                    "conversation_message_ids": [intent.message.message_id],
                })
            except VkAuthError:
                raise
            except VkTransientError:
                return EffectStatus.RETRYABLE
            except VkError:
                return EffectStatus.DENIED
            if not verifies_message(payload, intent.message, intent.target):
                return EffectStatus.DENIED
            if original is not None:
                original.append(payload["items"][0])
        if intent.purpose in _MESSAGE_ADMIN_LINKS:
            guard = await self._directory.guard_message_admin(intent.chat, intent.actor)
        else:
            guard = await self._directory.guard_target(
                intent.chat, intent.target, actor=intent.actor, kick=intent.message is None,
                rejoin=intent.rejoin, for_connection=panel,
            )
        if guard is not Guard.ALLOWED:
            return EffectStatus(guard.value)
        current = await self._store.get_chat(intent.chat)
        if not _current_scope(current, intent) or not (panel or self.supports(intent)):
            return EffectStatus.DENIED
        if panel and intent.mute and not (await self._directory.panel_acl(intent.chat))[0]:
            return EffectStatus.DENIED
        return None

    async def dispatch_claim(
        self, claim: OperationClaim, intent: SanctionIntent | None = None, *,
        stopping: Callable[[], bool] | None = None,
    ) -> EffectResult:
        op = claim.operation
        if intent is None:
            intent = SanctionIntent.recover(op)
        if (
            intent is None or op.status is not OperationStatus.CLAIMED or op.method != intent.method
            or op.operation_key != intent.key or op.peer_id != intent.chat.native_peer_id
            or op.group_id != self._store.bot_id or op.group_id != intent.chat.bot_id
        ):
            return EffectResult(EffectStatus.DENIED)
        panel = (self.panel_punishments and not self.supports(intent)
                 and (intent.mute or intent.rejoin))
        try:
            original: list[dict] = []
            decision = await self._guard(intent, original=original, panel=panel)
        except aiosqlite.Error:
            decision = EffectStatus.RETRYABLE
        except ScopeError:
            decision = EffectStatus.DENIED
        if stopping is not None and stopping():
            await self._operations.release_claim(claim)
            return EffectResult(EffectStatus.RETRYABLE, intent)
        if decision not in (None, EffectStatus.RETRYABLE):
            rejected = await self._operations.reject_claim(claim)
            return EffectResult(decision if rejected else EffectStatus.UNKNOWN, intent)
        authorized = True

        def verify_scope(conn: sqlite3.Connection, now: float) -> bool:
            nonlocal authorized
            allowed = self.supports(intent) or (panel and self.supports_panel_punishment(
                conn, now, intent.chat, intent.org_id, "mute" if intent.mute else "ban",
            ))
            authorized = (allowed and (stopping is None or not stopping())
                          and _durable_scope(conn, now, intent, panel_only=panel))
            return authorized

        request = await self._operations.begin_dispatch(claim, authorize=verify_scope)
        if request is None:
            return EffectResult(EffectStatus.UNKNOWN if authorized else EffectStatus.DENIED, intent)
        wire = request.params
        expected = intent.params
        # Older queued pins used the wrong field name; never resend an already-started write.
        legacy_pin = (
            intent.purpose == "manual_pin" and intent.message is not None
            and type(wire.get("cmid")) is int
            and wire == {"peer_id": op.peer_id, "cmid": intent.message.message_id}
        )
        if (
            request.claim.operation.method != intent.method
            or not legacy_pin and json.dumps(wire, sort_keys=True) != json.dumps(
                expected, sort_keys=True,
            )
        ):
            decision = EffectStatus.DENIED
        retry_code = None
        if decision is None:
            try:
                response = await self._client.call(op.method, expected)
                if intent.purpose == "manual_pin":
                    confirmed = verifies_pin(response, intent.message, intent.target,
                                             original=original[0])
                    decision = EffectStatus.APPLIED if confirmed else EffectStatus.UNKNOWN
                else:
                    decision = mutation_status(response, intent.message)
            except VkError as error:
                retry_code = mutation_error_code(error, intent.message)
                decision = mutation_error_status(error, retry_code)
            # Cancellation or an unexpected exception leaves running work for the
            # journal to reap as unknown; never release it back to the ready queue.
        if decision is EffectStatus.RETRYABLE:
            delayed = await self._operations.retry_not_accepted(
                request.claim, delay_seconds=_BACKOFF.get(retry_code, 2) + random.random(),
            )
            current = await self._operations.get(op.group_id, op.operation_key) if delayed else None
            if current is None:
                decision = EffectStatus.UNKNOWN
            elif current.status is OperationStatus.FAILED:
                decision = EffectStatus.DENIED
        else:
            outcome = {
                EffectStatus.APPLIED: OperationStatus.SUCCEEDED,
                EffectStatus.UNKNOWN: OperationStatus.UNKNOWN,
            }.get(decision, OperationStatus.FAILED)
            if not await self._operations.finish(request.claim, outcome=outcome):
                decision = EffectStatus.UNKNOWN
        return EffectResult(decision, intent)

    async def reject_claim(self, claim: OperationClaim) -> None:
        op = claim.operation
        if op.group_id == self._store.bot_id and op.method in SANCTION_METHODS:
            await self._operations.reject_claim(claim)


def join_stream_intact(conn: sqlite3.Connection, bot_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM vk_poll_cursor WHERE group_id = ? AND gap_reason IS NULL", (bot_id,),
    ).fetchone() is not None


def active_ban(conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int,
               user_id: int, *, panel_only: bool = False) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT id, created_at FROM punishments WHERE platform = 'vk' AND chat_id = ?
           AND org_id = ? AND user_id = ? AND kind = 'ban' AND effect = 'emulated'
           AND revoked_at IS NULL AND ("until" IS NULL OR "until" > ?)
           AND (NOT ? OR EXISTS (SELECT 1 FROM events e WHERE e.id=punishments.event_id
               AND e.platform='vk' AND e.bot_id=? AND e.chat_id=punishments.chat_id
               AND e.org_id=punishments.org_id AND e.user_id=punishments.user_id
               AND e.action='feed:ban'))
           ORDER BY created_at DESC, id DESC LIMIT 1""",
         (chat.chat_id, org_id, user_id, int(now), panel_only, chat.bot_id),
    ).fetchone()


def active_mode(
    conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int, kind: str,
) -> sqlite3.Row | None:
    """Pair the existing lockdown row with the last activation in the scoped journal."""
    if not join_stream_intact(conn, chat.bot_id):
        return None
    return conn.execute(
        '''SELECT e.id, l.created_at, l."until"
           FROM lockdowns l JOIN chats c USING (platform, chat_id) JOIN events e ON e.id = (
               SELECT id FROM events WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
               AND action = ? ORDER BY id DESC LIMIT 1
           )
           WHERE l.platform = 'vk' AND l.chat_id = ? AND l.kind = ?
           AND c.bot_id = ? AND c.native_peer_id = ? AND c.org_id = ? AND c.enabled = 1
           AND e.org_id = c.org_id AND e.user_id = l.created_by AND e.created_at = l.created_at
           AND (l."until" IS NULL OR l."until" > ?)''',
        (chat.bot_id, chat.chat_id, f"lockdown:{kind}_started", chat.chat_id, kind,
         chat.bot_id, chat.native_peer_id, org_id, now),
    ).fetchone()


def _durable_scope(
    conn: sqlite3.Connection, now: float, intent: SanctionIntent, *, panel_only: bool = False,
) -> bool:
    chat = intent.chat
    row = conn.execute(
        """SELECT mode FROM chats WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
           AND native_peer_id = ? AND org_id = ? AND peer_kind = 'conversation' AND enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id, intent.org_id),
    ).fetchone()
    if row is None or intent.automatic_mode is not None and row["mode"] != intent.automatic_mode:
        return False
    if intent.purpose not in _MESSAGE_ADMIN_LINKS and conn.execute(
        """SELECT 1 FROM immunities WHERE platform = 'vk' AND chat_id = ? AND user_id = ?
           AND "until" > ?""", (chat.chat_id, intent.target.user_id, int(now)),
    ).fetchone() is not None:
        return False
    if intent.mute and not active_mute(conn, now, chat, intent.org_id, intent.target.user_id,
                                      panel_only=panel_only):
        return False
    if intent.message is not None and intent.purpose in {"auto_delete", "review_delete", "mute_delete"}:
        if protected_original(conn, chat, intent.org_id, intent.message.message_id,
                              intent.target.user_id):
            return False
    if intent.warning_id is not None and conn.execute(
        """SELECT 1 FROM warnings WHERE id = ? AND platform = 'vk' AND chat_id = ? AND org_id = ?
           AND user_id = ? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)""",
        (intent.warning_id, chat.chat_id, intent.org_id, intent.target.user_id, int(now)),
    ).fetchone() is None:
        return False
    if intent.mode_event_id is not None:
        mode = active_mode(conn, now, chat, intent.org_id, "raid" if intent.raid else "ro")
        if mode is None or mode["id"] != intent.mode_event_id or conn.execute(
            "SELECT 1 FROM whitelist WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
            (chat.chat_id, intent.target.user_id),
        ).fetchone() is not None:
            return False
    if intent.raid and active_ban(conn, now, chat, intent.org_id, intent.target.user_id):
        return False
    if intent.is_ban or intent.rejoin:
        if not join_stream_intact(conn, chat.bot_id):
            return False
        active = active_ban(conn, now, chat, intent.org_id, intent.target.user_id, panel_only=panel_only)
        if intent.is_ban and (intent.ban_until and intent.ban_until <= now or active is not None):
            return False
        if intent.rejoin and (active is None or active["id"] != intent.ban_id):
            return False
    if intent.audit is None:
        return True
    event_id, purpose = intent.audit
    cmid = intent.message.message_id if intent.message is not None else None
    return conn.execute(
        """SELECT 1 FROM events WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
           AND org_id = ? AND id = ? AND user_id = ? AND action = ?
           AND (? IS NULL OR message_id = ?)""",
        (chat.bot_id, chat.chat_id, intent.org_id, event_id, intent.target.user_id,
          f"{_LINKS[purpose][1]}_pending", cmid, cmid),
    ).fetchone() is not None


def _current_scope(current: Chat | None, intent: SanctionIntent) -> bool:
    return (
        current is not None and current.enabled and current.org_id == intent.org_id
        and (intent.automatic_mode is None or current.mode == intent.automatic_mode)
    )


def verifies_message(payload: object, message: MessageRef, author: UserRef) -> bool:
    if not isinstance(payload, dict) or not _exact_int(payload.get("count"), 1):
        return False
    rows = payload.get("items")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    row = rows[0]
    return (
        "action" not in row and _exact_int(row.get("peer_id"), message.chat.native_peer_id)
        and _exact_int(row.get("conversation_message_id"), message.message_id)
        and _exact_int(row.get("from_id"), author.user_id)
    )


def verifies_pin(
    payload: object, message: MessageRef, author: UserRef, *, original: dict | None = None,
) -> bool:
    if not isinstance(payload, dict) or "error" in payload or "action" in payload:
        return False
    if "peer_id" in payload and not _exact_int(payload["peer_id"], message.chat.native_peer_id):
        return False
    if "conversation_message_id" in payload:
        return (_exact_int(payload["conversation_message_id"], message.message_id)
                and _exact_int(payload.get("from_id"), author.user_id))
    # The documented pinned-message object may omit the peer and CMID. A nonzero
    # global ID independently established by the original read is then mandatory.
    gid = original.get("id") if original is not None else None
    return (type(gid) is int and gid > 0 and _exact_int(payload.get("id"), gid)
            and _exact_int(payload.get("from_id"), author.user_id))


def _exact_int(value: object, expected: int | None) -> bool:
    return type(value) is int and value == expected


def mutation_status(payload: object, message: MessageRef | None) -> EffectStatus:
    if message is None:
        return EffectStatus.APPLIED if _exact_int(payload, 1) else EffectStatus.UNKNOWN
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        return EffectStatus.UNKNOWN
    row = payload[0]
    if (
        not _exact_int(row.get("conversation_message_id"), message.message_id)
        or "peer_id" in row and not _exact_int(row["peer_id"], message.chat.native_peer_id)
    ):
        return EffectStatus.UNKNOWN
    if "error" not in row and _exact_int(row.get("response"), 1):
        return EffectStatus.APPLIED
    return EffectStatus.UNKNOWN


def mutation_error_code(error: VkError, message: MessageRef | None = None) -> int | None:
    if isinstance(error, VkApiError):
        return error.code
    if isinstance(error, VkBatchError) and message is not None and len(error.items) == 1:
        item = error.items[0]
        if item.target_id == message.message_id and item.outcome == "rejected":
            return item.code
    return None


def mutation_error_status(error: VkError, code: int | None) -> EffectStatus:
    if isinstance(error, VkUnknownOutcome):
        return EffectStatus.UNKNOWN
    if code in _BACKOFF:
        return EffectStatus.RETRYABLE
    if code in _NOT_FOUND:
        return EffectStatus.NOT_FOUND
    if code in _DENIED or isinstance(error, VkFatalError):
        return EffectStatus.DENIED
    return EffectStatus.UNKNOWN
