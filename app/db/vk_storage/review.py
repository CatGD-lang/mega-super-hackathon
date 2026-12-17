"""Scoped, fenced SQLite transitions for VK review decisions."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import MUTE_APPLIED, _chat, protected_original, write_mute
from app.db.vk_storage.operations import SQLiteOperations, operation_key
from app.db.vk_storage.scoped import ChatRef
from app.services.review import DEFAULT_REVIEW_TTL
from app.services.strikes import DEFAULT_WARN_TTL
from app.texts import ru
from app.vk.domain.presentation import template
from app.vk.transport.events import CHAT_BASE, ButtonPress, IncomingMessage

LOCAL_CHOICES = {
    "keep": ru.REVIEW_KEEP_DONE,
    "warn": "Предупреждение записано. Сообщение не удалено.",
    "whitelist": ru.REVIEW_WHITELIST_DONE,
}
NATIVE_CHOICES = {
    "delete": "Удаление поставлено в очередь. Результат ещё не подтверждён.",
    "kick": "Исключение поставлено в очередь. Результат ещё не подтверждён.",
    "ban": "Исключение поставлено в очередь. Локальный бан ещё не подтверждён.",
}
REVIEW_CHOICES = LOCAL_CHOICES | NATIVE_CHOICES | {"mute": MUTE_APPLIED}
REVIEW_REPLY_TTL = 90


@dataclass(frozen=True, slots=True)
class ReviewSubject:
    author: int
    cmid: int | None
    ban_duration: int = 0
    score: int = 0
    rule_id: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ReviewSubject:
        return cls(row["user_id"], row["message_id"], row["ban_duration"], row["score"],
                   row["rule_id"])


@dataclass(frozen=True, slots=True)
class ReviewEffect:
    subject: ReviewSubject
    persist: Callable[[sqlite3.Connection, float, float], None]


class ReviewRecords(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    @staticmethod
    def _open(conn, now, source, destination, org_id, event_id):
        src, dest = _chat(conn, source), _chat(conn, destination)
        if (
            src is None or dest is None or source.bot_id != destination.bot_id
            or src["org_id"] != org_id or dest["org_id"] != org_id or org_id is None
            or (src["log_channel_id"] or source.chat_id) != destination.chat_id
        ):
            return None
        row = conn.execute(
            """SELECT events.*, ? AS ban_duration FROM events
               WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
               AND org_id = ? AND id = ? AND action = 'review' AND created_at > ?""",
            (src["ban_duration"], source.bot_id, source.chat_id, org_id, event_id,
             now - DEFAULT_REVIEW_TTL),
        ).fetchone()
        if row is not None and row["message_id"] is not None and protected_original(
            conn, source, org_id, row["message_id"], row["user_id"],
        ):
            return None
        return row

    async def allows_help(self, chat: ChatRef, org_id: int, event_id: int, author: int) -> bool:
        def read(conn, now):
            row = _chat(conn, chat)
            return row is not None and row["org_id"] == org_id and conn.execute(
                """SELECT 1 FROM events WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
                   AND org_id = ? AND id = ? AND user_id = ? AND action = 'review_no_punish'
                   AND created_at > ?""",
                (chat.bot_id, chat.chat_id, org_id, event_id, author, now - REVIEW_REPLY_TTL),
            ).fetchone() is not None

        return await self._run(read, write=False)

    async def open_subject(
        self, source: ChatRef, destination: ChatRef, org_id: int, event_id: int,
    ) -> ReviewSubject | None:
        def read(conn, now):
            row = self._open(conn, now, source, destination, org_id, event_id)
            return None if row is None else ReviewSubject.from_row(row)

        return await self._run(read, write=False)

    async def settle(
        self, claim: InboxClaim, source: ChatRef, destination: ChatRef, *,
        org_id: int, event_id: int, actor: int, target: int, decision: str, menu_cmid: int,
        effect: ReviewEffect | None = None,
        after_warning: Callable[[sqlite3.Connection, float, int, float], str] | None = None,
    ) -> bool:
        event = claim.event
        if (
            decision not in REVIEW_CHOICES or (effect is not None) != (decision in NATIVE_CHOICES)
            or not 0 < actor < CHAT_BASE
            or not isinstance(event, (ButtonPress, IncomingMessage))
            or event.native_author_id != actor or actor == target
            or claim.group_id != destination.bot_id or event.bot_id != claim.group_id
            or claim.peer_id != destination.native_peer_id or event.native_peer_id != claim.peer_id
            or not 0 < menu_cmid < 2**63
            or after_warning is not None and decision != "warn"
            or isinstance(event, ButtonPress) and event.cmid != menu_cmid
            or isinstance(event, IncomingMessage) and (
                event.reply is None or event.reply.native_peer_id != claim.peer_id
                or event.reply.native_author_id != -claim.group_id or event.reply.cmid != menu_cmid
            )
        ):
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            row = self._open(conn, now, source, destination, org_id, event_id)
            deadline = claim.received_at + REVIEW_REPLY_TTL
            if row is None or row["user_id"] != target or now >= deadline:
                return False
            if decision != "keep" and not 0 < target < CHAT_BASE:
                return False
            subject = ReviewSubject.from_row(row)
            if effect is not None and effect.subject != subject:
                return False
            if (decision in {"warn", "mute"} or effect is not None) and conn.execute(
                """SELECT 1 FROM immunities WHERE platform = 'vk' AND chat_id = ?
                   AND user_id = ? AND "until" > ?""", (source.chat_id, target, int(now)),
            ).fetchone() is not None:
                return False
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return False
            timestamp = int(now)
            reply = REVIEW_CHOICES[decision]
            conn.execute(
                "UPDATE events SET action = ? WHERE platform = 'vk' AND bot_id = ? "
                "AND chat_id = ? AND org_id = ? AND id = ? AND action = 'review'",
                (f"manual:{decision}" + ("_pending" if effect else ""),
                 source.bot_id, source.chat_id, org_id, event_id),
            )
            if effect is not None:
                effect.persist(conn, now, deadline)
            elif decision == "mute":
                settings = _chat(conn, source)
                write_mute(conn, now, source, org_id, target=target, actor=actor,
                           event_id=event_id, duration=settings["mute_duration"])
            elif decision == "warn":
                warning_id = conn.execute(
                    """INSERT INTO warnings(platform, chat_id, org_id, user_id, moderator_id,
                                            rule_id, reason, created_at, expires_at)
                       VALUES ('vk', ?, ?, ?, ?, ?, 'review', ?, ?) RETURNING id""",
                    (source.chat_id, org_id, target, actor, row["rule_id"], timestamp,
                     timestamp + DEFAULT_WARN_TTL),
                ).fetchone()[0]
                conn.execute(
                    """INSERT INTO punishments(platform, chat_id, org_id, user_id, kind, source,
                                               moderator_id, reason, event_id, created_at, "until")
                       VALUES ('vk', ?, ?, ?, 'warn', 'manual', ?, 'review', ?, ?, ?)""",
                    (source.chat_id, org_id, target, actor, event_id, timestamp,
                     timestamp + DEFAULT_WARN_TTL),
                )
                if after_warning is not None:
                    reply += after_warning(conn, now, warning_id, deadline)
            elif decision == "whitelist":
                conn.execute(
                    """INSERT INTO whitelist(platform, chat_id, user_id, added_by, reason,
                                             created_at)
                       VALUES ('vk', ?, ?, ?, 'review', ?)
                       ON CONFLICT(platform, chat_id, user_id) DO NOTHING""",
                    (source.chat_id, target, actor, timestamp),
                )
            # Confirmation contains no incident data and is enqueued only with the transition.
            if effect is None:
                reply = template(ru.REVIEW_DONE.format(event_id=event_id, decision=reply,
                                                       user_id=actor))
            SQLiteOperations.put_in_transaction(
                conn, now, claim.group_id,
                operation_key("vk-review-reply", claim.delivery_key, decision, claim.peer_id),
                peer_id=claim.peer_id, method="messages.send", deadline=deadline, max_attempts=1,
                params={"peer_id": claim.peer_id, "message": reply,
                        "disable_mentions": 1, "dont_parse_links": 1},
            )
            return True

        return await self._run(write)
