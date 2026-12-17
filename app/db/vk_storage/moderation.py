"""Atomic VK moderation records and review transitions on the shared SQLite."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.analysis.base import Verdict
from app.db.contract.models import Chat
from app.db.incident_text_store import clip_text, should_store_text
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.scoped import ChatRef
from app.vk.transport.events import CHAT_BASE, IncomingMessage, ServiceAction


def _chat(conn: sqlite3.Connection, chat: ChatRef) -> sqlite3.Row | None:
    if chat.platform != "vk" or chat.peer_kind != "conversation":
        return None
    return conn.execute(
        """SELECT * FROM chats WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
           AND native_peer_id = ? AND peer_kind = 'conversation' AND enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id),
    ).fetchone()


def _check_message(claim: InboxClaim, chat: ChatRef) -> bool:
    event = claim.event
    return (
        isinstance(event, IncomingMessage) and claim.group_id == chat.bot_id == event.bot_id
        and claim.peer_id == chat.native_peer_id == event.native_peer_id
        and (event.chat_id is None or chat.chat_id == event.chat_id)
    )


def active_warning_count(conn, now, chat, org_id, target) -> int:
    return conn.execute(
        """SELECT count(*) FROM warnings WHERE platform = 'vk' AND chat_id = ? AND org_id IS ?
           AND user_id = ? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)""",
        (chat.chat_id, org_id, target, int(now)),
    ).fetchone()[0]


def protected_original(conn, chat: ChatRef, org_id: int, cmid: int, author: int) -> bool:
    return conn.execute(
        """SELECT 1 FROM events WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
           AND org_id = ? AND message_id = ? AND user_id = ? AND action = 'review_no_punish'""",
        (chat.bot_id, chat.chat_id, org_id, cmid, author),
    ).fetchone() is not None


def reset_warnings(conn, now, chat, org_id, target, through_id) -> None:
    # Do not revoke a newer warning issued while the provider request was in flight.
    conn.execute(
        """UPDATE warnings SET revoked_at = ? WHERE platform = 'vk' AND chat_id = ?
           AND org_id = ? AND user_id = ? AND id <= ? AND revoked_at IS NULL
           AND (expires_at IS NULL OR expires_at > ?)""",
        (int(now), chat.chat_id, org_id, target, through_id, int(now)),
    )


def _first(conn: sqlite3.Connection, chat: ChatRef, author: int) -> bool:
    return 0 < author < CHAT_BASE and conn.execute(
        "SELECT 1 FROM seen_users WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
        (chat.chat_id, author),
    ).fetchone() is None


def _remember(conn: sqlite3.Connection, now: float, chat: ChatRef, author: int) -> None:
    if 0 < author < CHAT_BASE:
        # This is an observed author, not proof of a join, adder or current role.
        conn.execute(
            """INSERT INTO seen_users(platform, chat_id, user_id, first_seen, last_seen)
               VALUES ('vk', ?, ?, ?, ?)
               ON CONFLICT(platform, chat_id, user_id) DO UPDATE
               SET last_seen = MAX(last_seen, excluded.last_seen)""",
            (chat.chat_id, author, int(now), int(now)),
        )


class ModerationRecords(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    async def reconcile_chat(
        self, claim: InboxClaim, chat: ChatRef, *, enabled: bool | None, title: str | None,
    ) -> bool:
        event = claim.event
        if (
            not isinstance(event, ServiceAction) or chat.peer_kind != "conversation"
            or chat.platform != "vk" or claim.group_id != chat.bot_id or event.bot_id != chat.bot_id
            or claim.peer_id != chat.native_peer_id or event.native_peer_id != claim.peer_id
            or event.chat_id is not None and event.chat_id != chat.chat_id
        ):
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return False
            if enabled is not None or title is not None:
                conn.execute(
                    """UPDATE chats SET enabled = COALESCE(?, enabled),
                       title = COALESCE(?, title), updated_at = ? WHERE platform = 'vk'
                       AND bot_id = ? AND native_peer_id = ? AND chat_id = ?
                       AND peer_kind = 'conversation'""",
                    (enabled, title, int(now), chat.bot_id, chat.native_peer_id, chat.chat_id),
                )
            return True

        return await self._run(write)

    async def first_observed(self, claim: InboxClaim, chat: ChatRef) -> bool:
        return _check_message(claim, chat) and await self._run(
            lambda conn, now: _chat(conn, chat) is not None
            and SQLiteInbox.owns_in_transaction(conn, now, claim)
            and _first(conn, chat, claim.event.native_author_id), write=False,
        )

    async def has_emulated_mute(
        self, chat: ChatRef, org_id: int, user_id: int, *,
        eligible: Callable[[sqlite3.Connection, float], bool] | None = None,
        occurred_at: int | None = None,
    ) -> bool:
        return await self._run(
            lambda conn, now: (eligible is None or eligible(conn, now))
            and active_mute(conn, now, chat, org_id, user_id, panel_only=eligible is not None,
                            occurred_at=occurred_at), write=False,
        )

    async def observe(self, claim: InboxClaim, chat: ChatRef, *, complete: bool) -> bool:
        """Remember an original author before a command or finish a non-incident atomically."""
        if not _check_message(claim, chat):
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if _chat(conn, chat) is None:
                return False
            check = (SQLiteInbox.finish_in_transaction if complete
                     else SQLiteInbox.owns_in_transaction)
            if not check(conn, now, claim):
                return False
            _remember(conn, now, chat, claim.event.native_author_id)
            return True

        return await self._run(write)


    async def record(
        self, claim: InboxClaim, chat: ChatRef, expected: Chat, verdict: Verdict, *,
        findings: list[dict], action: str, first_observed: bool,
        warning: tuple[str, int] | None = None,
        after_record: Callable[[sqlite3.Connection, float, int], None] | None = None,
        after_warning: Callable[[sqlite3.Connection, float, int, int], None] | None = None,
    ) -> int | None:
        event = claim.event
        if not _check_message(claim, chat):
            return None

        def write(conn: sqlite3.Connection, now: float) -> int | None:
            row = _chat(conn, chat)
            if (row is None or Chat.from_row(row) != expected
                    or _first(conn, chat, event.native_author_id) != first_observed):
                return None
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return None
            _remember(conn, now, chat, event.native_author_id)
            timestamp = int(now)
            rule = verdict.top_finding.rule_id if verdict.top_finding else None
            cmid = event.cmid if type(event.cmid) is int and 0 < event.cmid < 2**63 else None
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, message_id, user_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                (chat.bot_id, chat.chat_id, row["org_id"], cmid, event.native_author_id,
                 verdict.action.value, verdict.score, json.dumps(findings, ensure_ascii=False),
                 action, rule, timestamp),
            ).fetchone()[0]
            if should_store_text(verdict) and (text := clip_text(event.text)):
                conn.execute(
                    """INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at)
                       VALUES ('vk', ?, ?, ?, ?)""", (event_id, chat.chat_id, text, timestamp),
                )
            if warning is not None and not verdict.no_punish:
                warning_id = conn.execute(
                    """INSERT INTO warnings(platform, chat_id, org_id, user_id, rule_id,
                                            reason, created_at, expires_at)
                       VALUES ('vk', ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                    (chat.chat_id, row["org_id"], event.native_author_id, rule, warning[0],
                     timestamp, timestamp + warning[1]),
                ).fetchone()[0]
                if after_warning is not None:
                    after_warning(conn, now, event_id, warning_id)
            if after_record is not None:
                after_record(conn, now, event_id)
            return event_id

        return await self._run(write)


def active_mute(
    conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int, target: int, *,
    panel_only: bool = False, occurred_at: int | None = None,
) -> bool:
    return conn.execute(
        """SELECT 1 FROM punishments WHERE platform = 'vk' AND chat_id = ? AND org_id = ?
           AND user_id = ? AND kind = 'mute' AND effect = 'emulated' AND revoked_at IS NULL
           AND ("until" IS NULL OR "until" > ?)
           AND (? IS NULL OR created_at < ?)
           AND (NOT ? OR EXISTS (SELECT 1 FROM events e WHERE e.id=punishments.event_id
               AND e.platform='vk' AND e.bot_id=? AND e.chat_id=punishments.chat_id
               AND e.org_id=punishments.org_id AND e.user_id=punishments.user_id
               AND e.action='feed:mute'))""",
        (chat.chat_id, org_id, target, int(now), occurred_at, occurred_at, panel_only, chat.bot_id),
    ).fetchone() is not None


MUTE_APPLIED = (
    "Локальный мут записан. Бот может удалять новые наблюдаемые сообщения после публикации; "
    "права VK не изменены."
)


def write_mute(
    conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int,
    *, target: int, actor: int | None, event_id: int, duration: int,
    source: str = "manual", reason: str = "manual",
) -> None:
    stamp = int(now)
    conn.execute(
        """INSERT INTO punishments(platform, chat_id, org_id, user_id, kind, source,
                                  moderator_id, reason, event_id, created_at, "until", effect)
           VALUES ('vk', ?, ?, ?, 'mute', ?, ?, ?, ?, ?, ?, 'emulated')""",
        (chat.chat_id, org_id, target, source, actor, reason, event_id, stamp,
         stamp + duration if duration else None),
    )
