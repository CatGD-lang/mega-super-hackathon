"""VK reply-only reports; dedup and cooldown share the review transaction."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.db.incident_text_store import clip_text
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message, protected_original
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.reports import EXCERPT_MAX, REPORT_COOLDOWN, REPORT_RULE_ID
from app.texts import ru
from app.vk.domain.commands import MessageArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, is_human
from app.vk.domain.presentation import template

_UNCONFIRMED = "Не удалось подтвердить, что сообщение принадлежит участнику VK вне штата."


class Reports(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory = directory

    async def submit(
        self, claim: InboxClaim, chat: ChatRef, args: MessageArgs, *, expected_org: int | None,
    ) -> tuple[int | None, tuple[str, ...]]:
        if not _check_message(claim, chat) or not is_human(claim.event.native_author_id):
            return None, ()
        event, message = claim.event, args.target
        quote, reporter = event.reply, event.native_author_id
        if (
            quote is None or message is None or message.chat != chat
            or quote.native_peer_id != claim.peer_id or quote.cmid != message.message_id
        ):
            return None, (_UNCONFIRMED,)
        if quote.native_author_id == reporter:
            return None, (ru.REPORT_SELF,)
        if quote.native_author_id == -chat.bot_id:
            return None, (ru.REPORT_BOT,)
        if not is_human(quote.native_author_id):
            return None, (ru.REPORT_NO_AUTHOR,)
        if expected_org is None:
            return None, ("Жалобы доступны после привязки беседы к организации.",)
        target = quote.native_author_id
        member = await self._directory.member(chat, UserRef("vk", target))
        if member is None or member.admin is None:
            return None, (_UNCONFIRMED,)
        if member.admin:
            return None, (ru.REPORT_STAFF,)

        def write(conn: sqlite3.Connection, now: float) -> int | None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return None
            if conn.execute(
                "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
                (chat.chat_id, target),
            ).fetchone() is not None:
                ReplyQueue.complete_in_transaction(conn, now, claim, (ru.REPORT_STAFF,))
                return None
            if protected_original(conn, chat, expected_org, message.message_id, target):
                ReplyQueue.complete_in_transaction(
                    conn, now, claim, ("Для этого сообщения нельзя открыть повторную проверку.",),
                )
                return None
            stamp = int(now)
            prior = conn.execute(
                "SELECT 1 FROM reports WHERE platform = 'vk' AND chat_id = ? AND org_id = ? "
                "AND message_id = ?",
                (chat.chat_id, expected_org, message.message_id),
            ).fetchone()
            if prior is not None:
                ReplyQueue.complete_in_transaction(
                    conn, now, claim, (ru.REPORT_DUPLICATE,),
                )
                return None
            last = conn.execute(
                "SELECT MAX(created_at) FROM reports WHERE platform = 'vk' "
                "AND chat_id = ? AND org_id = ? AND reporter_id = ?",
                (chat.chat_id, expected_org, reporter),
            ).fetchone()[0]
            if last is not None and (remaining := last + REPORT_COOLDOWN - stamp) > 0:
                ReplyQueue.complete_in_transaction(
                    conn, now, claim, (ru.REPORT_COOLDOWN.format(seconds=remaining),),
                )
                return None
            if not ReplyQueue.complete_in_transaction(
                conn, now, claim, (template(ru.REPORT_ACCEPTED),),
            ):
                return None
            findings = [{"rule_id": REPORT_RULE_ID, "title": "Жалоба участника",
                         "category": "report", "severity": "low", "score": 0}]
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, message_id, user_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'review', 0, ?, 'review', ?, ?) RETURNING id""",
                (chat.bot_id, chat.chat_id, expected_org, message.message_id, target,
                 json.dumps(findings, ensure_ascii=False), REPORT_RULE_ID, stamp),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO reports(platform, chat_id, message_id, reporter_id, target_id,
                                       event_id, created_at, org_id)
                   VALUES ('vk', ?, ?, ?, ?, ?, ?, ?)""",
                (chat.chat_id, message.message_id, reporter, target, event_id, stamp, expected_org),
            )
            # Keep reporter/context out of both peer replies and the durable send journal.
            excerpt = " ".join(quote.text.split())[:EXCERPT_MAX]
            text = clip_text("\n".join(part for part in (args.reason, excerpt) if part))
            if text:
                conn.execute(
                    """INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at)
                       VALUES ('vk', ?, ?, ?, ?)""", (event_id, chat.chat_id, text, stamp),
                )
            return event_id

        return await self._run(write), ()
