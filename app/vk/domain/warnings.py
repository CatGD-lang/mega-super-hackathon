"""Local VK warning commands; no provider mutation or implied limit effect."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.db.contract.models import Chat
from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.strikes import DEFAULT_WARN_TTL, Punishment, StrikePolicy
from app.vk.domain.commands import NOT_FOUND, SanctionArgs, TargetArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, Guard, is_human

_ACTIVE = "revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"


class Warnings(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory = directory

    async def apply(
        self, claim: InboxClaim, chat: ChatRef, args: SanctionArgs | TargetArgs,
    ) -> tuple[str, ...]:
        event, target = claim.event, args.target
        if not _check_message(claim, chat) or not is_human(event.native_author_id):
            return ()
        if (not isinstance(target, UserRef) or target.platform != "vk"
                or not is_human(target.user_id)):
            return (NOT_FOUND,)
        issue = isinstance(args, SanctionArgs)
        actor = UserRef("vk", event.native_author_id)
        uid = target.user_id
        expected = await self._run(lambda conn, now: _chat(conn, chat), write=False)
        if expected is None:
            return ()
        verdict = await self._directory.guard_target(chat, target, actor=actor)
        if verdict is not Guard.ALLOWED:
            return ("Не удалось подтвердить права или допустимость этой цели VK.",)
        quote = event.reply
        cmid = (quote.cmid if quote and quote.native_peer_id == claim.peer_id
                and quote.native_author_id == uid else None)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != expected["org_id"]
                    or now >= claim.received_at + REPLY_TTL):
                return
            stamp = int(now)
            if conn.execute(
                """SELECT 1 FROM immunities WHERE platform = 'vk' AND chat_id = ?
                   AND user_id = ? AND "until" > ?""", (chat.chat_id, uid, stamp),
            ).fetchone() is not None:
                return
            scope = (chat.chat_id, row["org_id"], uid)
            count = conn.execute(
                "SELECT count(*) FROM warnings WHERE platform = 'vk' AND chat_id = ? "
                f"AND org_id IS ? AND user_id = ? AND {_ACTIVE}", (*scope, stamp),
            ).fetchone()[0]
            if issue:
                policy = StrikePolicy.from_chat(Chat.from_row(row))
                decision = policy.escalate(count)
                text = f"Предупреждение выдано: {decision.warnings_after} из {policy.max_warnings}."
                if decision.punishment is not Punishment.WARN:
                    text += " Мера на лимите недоступна в этой беседе VK; применён только варн."
            else:
                text = f"Снято активных предупреждений: {count}."
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (text,)):
                return
            if not issue:
                conn.execute(
                    "UPDATE warnings SET revoked_at = ? WHERE platform = 'vk' AND chat_id = ? "
                    f"AND org_id IS ? AND user_id = ? AND {_ACTIVE}", (stamp, *scope, stamp),
                )
                conn.execute(
                    "UPDATE punishments SET revoked_at = ? WHERE platform = 'vk' AND chat_id = ? "
                    "AND org_id IS ? AND user_id = ? AND kind = 'warn' AND revoked_at IS NULL "
                    'AND ("until" IS NULL OR "until" > ?)', (stamp, *scope, stamp),
                )
                return
            reason = args.reason or "manual"
            expires = stamp + DEFAULT_WARN_TTL
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, message_id, user_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'allow', 0, '[]', 'manual:warn', 'manual', ?)
                   RETURNING id""",
                (chat.bot_id, chat.chat_id, row["org_id"], cmid, uid, stamp),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO warnings(platform, chat_id, org_id, user_id, moderator_id,
                                        rule_id, reason, created_at, expires_at)
                   VALUES ('vk', ?, ?, ?, ?, 'manual', ?, ?, ?)""",
                (*scope, actor.user_id, reason, stamp, expires),
            )
            conn.execute(
                """INSERT INTO punishments(platform, chat_id, org_id, user_id, kind, source,
                                           moderator_id, reason, event_id, created_at, "until")
                   VALUES ('vk', ?, ?, ?, 'warn', 'manual', ?, ?, ?, ?, ?)""",
                (*scope, actor.user_id, reason, event_id, stamp, expires),
            )

        await self._run(write)
        return ()
