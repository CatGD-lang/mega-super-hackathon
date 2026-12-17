"""Read VK moderation history and queue the answer in the same scoped transaction."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.operations import Operation
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.vk.domain.commands import (
    ACCESS_DENIED,
    NOT_FOUND,
    ParsedCommand,
    TargetArgs,
    _display,
    lastlog_entry,
    render_lastlog,
)
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue, reply_key
from app.vk.domain.membership import is_human, matches_event
from app.vk.domain.presentation import member_card
from app.vk.transport.events import CHAT_BASE, IncomingMessage

COMMANDS = frozenset({"lastlog", "me", "status"})
HISTORY_REPLY_PREFIX = "vk-history-v1:"
_HISTORY_KEY = re.compile(r"(-[0-9]{16}):(none|[1-9][0-9]{0,18}):[a-f0-9]{64}")
_AUDIT = {"lastlog", "status"}


def _lastlog(
    conn: sqlite3.Connection, chat: ChatRef, org_id: int | None, limit: int,
) -> tuple[str, ...]:
    # Events are audit metadata: incident-body retention and review expiry do not
    # apply here. Do not fetch findings or message content. Rule codes are labeled before delivery.
    rows = conn.execute(
        """SELECT id, created_at, verdict, score, rule_id, action FROM events
           WHERE platform = 'vk' AND chat_id = ? AND bot_id = ? AND org_id IS ?
           ORDER BY created_at DESC, id DESC LIMIT ?""",
        (chat.chat_id, chat.bot_id, org_id, max(1, min(20, limit))),
    ).fetchall()
    return render_lastlog([lastlog_entry(*row) for row in rows])


def _status(
    conn: sqlite3.Connection, scope: tuple[int, int, int | None], now: float, limit: int,
    *, command: str, self_view: bool,
) -> list[str]:
    chat_id, user_id, _ = scope
    seen = conn.execute(
        """SELECT full_name, COALESCE(joined_at, first_seen) AS joined FROM seen_users
           WHERE platform = 'vk' AND chat_id = ? AND user_id = ?""", (chat_id, user_id),
    ).fetchone()
    warnings = conn.execute(
        """SELECT count(*) FROM warnings WHERE platform = 'vk' AND chat_id = ?
           AND user_id = ? AND org_id IS ? AND revoked_at IS NULL
           AND (expires_at IS NULL OR expires_at > ?)""", (*scope, now),
    ).fetchone()[0]
    measures = conn.execute(
        '''SELECT kind, "until" FROM punishments WHERE platform = 'vk' AND chat_id = ?
           AND user_id = ? AND org_id IS ? AND effect = 'emulated' AND kind IN ('mute', 'ban')
           AND revoked_at IS NULL AND ("until" IS NULL OR "until" > ?)
           ORDER BY created_at DESC, id DESC LIMIT 500''', (*scope, now),
    ).fetchall()
    return member_card(
        _display(seen["full_name"] or "") if seen else "", user_id,
        seen["joined"] if seen else None,
        warnings, limit, [tuple(row) for row in measures], command=command, self_view=self_view,
    )


class History(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    async def allows_delivery(self, operation: Operation) -> bool:
        """Recheck prefixed operations even after restart, before VK dispatch."""
        key = operation.operation_key
        if operation.method != "messages.send" or not key.startswith(HISTORY_REPLY_PREFIX):
            return False
        scope = _HISTORY_KEY.fullmatch(key[len(HISTORY_REPLY_PREFIX):])
        if scope is None:
            return False
        chat_id, org_id = int(scope[1]), None if scope[2] == "none" else int(scope[2])
        if org_id is not None and org_id > 2**63 - 1:
            return False

        def verify(conn: sqlite3.Connection, now: float) -> bool:
            return now < operation.deadline and conn.execute(
                """SELECT 1 FROM chats WHERE platform = 'vk' AND chat_id = ? AND bot_id = ?
                   AND native_peer_id = ? AND org_id IS ? AND enabled = 1""",
                (chat_id, operation.group_id, operation.peer_id, org_id),
            ).fetchone() is not None

        return await self._run(verify, write=False)

    async def apply(
        self, claim: InboxClaim, chat: ChatRef, parsed: ParsedCommand, *,
        expected_org: int | None, access: Access,
    ) -> tuple[str, ...] | None:
        """Use after the command gate with its fresh source-chat access and org.

        ``None`` means not ours; ``()`` consumes without a separate runner reply.
        Nicknames must already be resolved and must never fall back to seen-cache lookup.
        """
        name, args, event = parsed.name, parsed.args, claim.event
        if name not in COMMANDS:
            return None
        if expected_org is not None and (
            type(expected_org) is not int or not 0 < expected_org <= 2**63 - 1
        ):
            return ()
        if (
            not isinstance(event, IncomingMessage) or claim.peer_id != event.native_peer_id
            or not matches_event(event, chat, claim.group_id)
            or not is_human(event.native_author_id)
        ):
            return ()
        actor_id = event.native_author_id
        if chat.peer_kind == "dm":
            if name != "lastlog" or actor_id != claim.peer_id:
                return ()
        elif chat.peer_kind != "conversation" or claim.peer_id <= CHAT_BASE:
            return ()

        def finish(conn: sqlite3.Connection, now: float) -> None:
            row = conn.execute(
                """SELECT max_warnings FROM chats WHERE platform = 'vk' AND chat_id = ?
                   AND bot_id = ? AND native_peer_id = ? AND peer_kind = ?
                   AND org_id IS ? AND enabled = 1""",
                (chat.chat_id, claim.group_id, claim.peer_id, chat.peer_kind, expected_org),
            ).fetchone()
            if (row is None or now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return
            if name in _AUDIT and (access < Access.AUDITOR or (
                chat.peer_kind == "conversation" and access != Access.ADMIN and conn.execute(
                    "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
                    "AND role IN ('auditor', 'moderator')", (chat.chat_id, actor_id),
                ).fetchone() is None
            )):
                lines = ACCESS_DENIED,
            elif name == "lastlog" and type(args) is int:
                lines = _lastlog(conn, chat, expected_org, args)
            elif name in {"me", "status"} and isinstance(args, TargetArgs):
                target = args.target
                if target is None and name == "me":
                    target = UserRef("vk", actor_id)
                lines = (NOT_FOUND,)
                if (isinstance(target, UserRef) and target.platform == "vk"
                        and is_human(target.user_id)):
                    lines = _status(
                        conn, (chat.chat_id, target.user_id, expected_org), now, row[0],
                        command=name, self_view=args.target is None,
                    )
            else:
                return
            pages = tuple(lines)
            if not ReplyQueue.complete_in_transaction(conn, now, claim, pages):
                return
            # ReplyQueue owns body formatting and inbox completion. Give every
            # queued page a durable org binding before exposing it to the sender.
            org_token = "none" if expected_org is None else str(expected_org)
            for index in range(len(pages)):
                key = reply_key(claim, index)
                conn.execute(
                    "UPDATE vk_operations SET operation_key = ? "
                    "WHERE group_id = ? AND peer_id = ? AND operation_key = ?",
                    (f"{HISTORY_REPLY_PREFIX}{chat.chat_id}:{org_token}:{key}",
                     claim.group_id, claim.peer_id, key),
                )

        await self._run(finish)
        return ()
