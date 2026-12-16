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
from app.vk.transport.events import IncomingMessage


def _chat(conn: sqlite3.Connection, chat: ChatRef) -> sqlite3.Row | None:
    if chat.platform != "vk" or chat.peer_kind != "conversation":
        return None
    return conn.execute(
        """SELECT * FROM chats WHERE platform = 'vk' AND bot_id = ? AND chat_id = ?
           AND native_peer_id = ? AND peer_kind = 'conversation' AND enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id),
    ).fetchone()


class ModerationRecords(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    async def record(
        self, claim: InboxClaim, chat: ChatRef, expected: Chat, verdict: Verdict, *,
        findings: list[dict], action: str, warning: tuple[str, int] | None = None,
    ) -> int | None:
        event = claim.event
        if (
            not isinstance(event, IncomingMessage) or claim.group_id != chat.bot_id
            or claim.peer_id != chat.native_peer_id or event.bot_id != claim.group_id
            or event.native_peer_id != claim.peer_id
        ):
            return None

        def write(conn: sqlite3.Connection, now: float) -> int | None:
            row = _chat(conn, chat)
            if row is None or Chat.from_row(row) != expected:
                return None
            if not SQLiteInbox.finish_in_transaction(conn, now, claim):
                return None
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
                conn.execute(
                    """INSERT INTO warnings(platform, chat_id, org_id, user_id, rule_id,
                                            reason, created_at, expires_at)
                       VALUES ('vk', ?, ?, ?, ?, ?, ?, ?)""",
                    (chat.chat_id, row["org_id"], event.native_author_id, rule, warning[0],
                     timestamp, timestamp + warning[1]),
                )
            return event_id

        return await self._run(write)
