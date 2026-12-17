"""Manual VK restrictions, with one fence for intent, disclosure and inbox."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import MUTE_APPLIED, _chat, _check_message, write_mute
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.vk.domain.commands import UNAVAILABLE, SanctionArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.effects import SanctionExecutor, SanctionIntent
from app.vk.domain.membership import Directory, Guard, is_human

COMMANDS = frozenset({"mute", "kick"})
_QUEUED = "Исключение поставлено в очередь. Результат ещё не подтверждён."
_DENIED = "Не удалось подтвердить права или допустимость цели в исходной беседе VK."


class ManualSanctions(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, executor: SanctionExecutor, *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory, self._executor = directory, executor

    async def apply(
        self, claim: InboxClaim, chat: ChatRef, name: str, args: object, *,
        expected_org: int | None,
    ) -> tuple[str, ...]:
        if (name not in COMMANDS or not isinstance(args, SanctionArgs)
                or not _check_message(claim, chat) or not is_human(claim.event.native_author_id)
                or not isinstance(args.target, UserRef) or args.target.platform != "vk"
                or not is_human(args.target.user_id)):
            return ()
        mute = name == "mute"
        if expected_org is None or not (
            self._executor.supports_mute(chat) if mute
            else self._executor.supports_action(chat, deletes=False)
        ):
            return (UNAVAILABLE,)
        actor = UserRef("vk", claim.event.native_author_id)
        guard = await self._directory.guard_target(chat, args.target, actor=actor, kick=not mute)
        if guard is not Guard.ALLOWED:
            return (_DENIED,)
        access = await self._directory.conversation_access(chat, actor)
        if access < Access.MODERATOR:
            return (_DENIED,)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            deadline = claim.received_at + REPLY_TTL
            if (row is None or row["org_id"] != expected_org or now >= deadline
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return
            uid = args.target.user_id
            if not guard_local(conn, now, chat, access, actor.user_id, uid):
                reply = _DENIED
            else:
                tag = "manual:mute" if mute else "manual:kick_pending"
                event_id = conn.execute(
                    """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, verdict,
                                          score, findings_json, action, rule_id, created_at)
                       VALUES ('vk', ?, ?, ?, ?, 'allow', 0, '[]', ?, 'manual', ?) RETURNING id""",
                    (chat.bot_id, chat.chat_id, expected_org, uid, tag, int(now)),
                ).fetchone()[0]
                if mute:
                    duration = row["mute_duration"] if args.duration is None else args.duration
                    write_mute(conn, now, chat, expected_org, target=uid, actor=actor.user_id,
                               event_id=event_id, duration=duration)
                    reply = MUTE_APPLIED
                else:
                    intent = SanctionIntent(claim.delivery_key, chat, expected_org, args.target,
                                            actor=actor, audit=(event_id, "manual_kick"))
                    intent.persist(conn, now, deadline=deadline)
                    reply = _QUEUED
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (reply,)):
                raise RuntimeError("VK manual sanction lost its inbox fence")

        await self._run(write)
        return ()


def guard_local(conn, now, chat, access, actor, target) -> bool:
    return (access != Access.MODERATOR or conn.execute(
        "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
        "AND role = 'moderator'",
        (chat.chat_id, actor),
    ).fetchone() is not None) and conn.execute(
        """SELECT 1 FROM immunities WHERE platform = 'vk' AND chat_id = ? AND user_id = ?
           AND "until" > ?""", (chat.chat_id, target, int(now)),
    ).fetchone() is None
