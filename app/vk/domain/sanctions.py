"""Manual VK restrictions, with one fence for intent, disclosure and inbox."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.commands import Access
from app.db.incident_text_store import clip_text
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import MUTE_APPLIED, _chat, _check_message, write_mute
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.vk.domain.commands import UNAVAILABLE, MessageArgs, SanctionArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.effects import SanctionExecutor, SanctionIntent, active_ban, join_stream_intact
from app.vk.domain.membership import Directory, Guard, is_human, matches_event
from app.vk.transport.events import IncomingMessage, MemberChange

COMMANDS = frozenset({"mute", "kick", "ban", "dm", "pin", "npin", "unpin", "unpinall"})
_QUEUED = "Исключение поставлено в очередь. Результат ещё не подтверждён."
_BAN_QUEUED = "Исключение поставлено в очередь. Локальный бан ещё не подтверждён."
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
        if name == "dm" and isinstance(args, MessageArgs):
            return await self._delete(claim, chat, args, expected_org)
        if name in {"pin", "npin"} and isinstance(args, MessageArgs):
            return await self._pin(claim, chat, args, expected_org)
        if name in {"unpin", "unpinall"}:
            return ("Снятие закрепа недоступно: VK не гарантирует снятие только нужного закрепа.",)
        if (name not in COMMANDS or not isinstance(args, SanctionArgs)
                or not _check_message(claim, chat) or not is_human(claim.event.native_author_id)
                or not isinstance(args.target, UserRef) or args.target.platform != "vk"
                or not is_human(args.target.user_id)):
            return ()
        mute, ban = name == "mute", name == "ban"
        def supported() -> bool:
            if mute:
                return self._executor.supports_mute(chat)
            if ban:
                return self._executor.supports_ban(chat)
            return self._executor.supports_action(chat, deletes=False)

        if expected_org is None or not supported():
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
            if not supported() or ban and not join_stream_intact(conn, chat.bot_id):
                reply = UNAVAILABLE
            elif not guard_local(conn, now, chat, access, actor.user_id, uid):
                reply = _DENIED
            else:
                tag = "manual:mute" if mute else f"manual:{name}_pending"
                event_id = conn.execute(
                    """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, verdict,
                                          score, findings_json, action, rule_id, created_at)
                       VALUES ('vk', ?, ?, ?, ?, 'allow', 0, '[]', ?, 'manual', ?) RETURNING id""",
                    (chat.bot_id, chat.chat_id, expected_org, uid, tag, int(now)),
                ).fetchone()[0]
                if name == "kick" and (reason := clip_text(args.reason)):
                    conn.execute(
                        """INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at)
                           VALUES ('vk', ?, ?, ?, ?)""",
                        (event_id, chat.chat_id, reason, int(now)),
                    )
                if mute:
                    write_mute(conn, now, chat, expected_org, target=uid, actor=actor.user_id,
                               event_id=event_id, duration=args.duration or 0)
                    reply = MUTE_APPLIED
                else:
                    duration = args.duration
                    until = (int(now) + duration if duration else 0) if ban else None
                    intent = SanctionIntent(claim.delivery_key, chat, expected_org, args.target,
                                             actor=actor, audit=(event_id, f"manual_{name}"),
                                             ban_until=until)
                    intent.persist(conn, now, deadline=deadline)
                    reply = _BAN_QUEUED if ban else _QUEUED
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (reply,)):
                raise RuntimeError("VK manual sanction lost its inbox fence")

        await self._run(write)
        return ()

    @staticmethod
    def _reply_author(claim: InboxClaim, chat: ChatRef, args: MessageArgs) -> UserRef | None:
        event = claim.event
        if (not isinstance(event, IncomingMessage) or not _check_message(claim, chat)
                or not is_human(event.native_author_id) or args.target is None
                or args.target.chat != chat or event.reply is None
                or event.reply.native_peer_id != chat.native_peer_id
                or event.reply.cmid != args.target.message_id or event.cmid == event.reply.cmid
                or not is_human(event.reply.native_author_id)):
            return None
        return UserRef("vk", event.reply.native_author_id)

    async def _delete(
        self, claim: InboxClaim, chat: ChatRef, args: MessageArgs, org: int | None,
    ) -> tuple[str, ...]:
        event = claim.event
        target = self._reply_author(claim, chat, args)
        if target is None:
            return (_DENIED,)
        if org is None or not self._executor.supports_action(chat, deletes=True):
            return (UNAVAILABLE,)
        actor = UserRef("vk", event.native_author_id)
        if await self._directory.guard_message_admin(chat, actor) is not Guard.ALLOWED:
            return (_DENIED,)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            deadline = claim.received_at + REPLY_TTL
            if (row is None or row["org_id"] != org or now >= deadline
                    or not self._executor.supports_action(chat, deletes=True)
                    or not SQLiteInbox.finish_in_transaction(conn, now, claim)):
                return
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, message_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'allow', 0, '[]', 'manual:dm_pending',
                           'manual', ?) RETURNING id""",
                (chat.bot_id, chat.chat_id, org, target.user_id, args.target.message_id, int(now)),
            ).fetchone()[0]
            SanctionIntent(
                claim.delivery_key, chat, org, target, actor=actor, message=args.target,
                audit=(event_id, "manual_dm"), command_cmid=event.cmid,
            ).persist(conn, now, deadline=deadline)

        await self._run(write)
        return ()

    async def _pin(
        self, claim: InboxClaim, chat: ChatRef, args: MessageArgs, org: int | None,
    ) -> tuple[str, ...]:
        target = self._reply_author(claim, chat, args)
        if target is None:
            return (_DENIED,)
        if org is None or not self._executor.supports_pin(chat, org):
            return (UNAVAILABLE,)
        actor = UserRef("vk", claim.event.native_author_id)
        if await self._directory.guard_message_admin(chat, actor) is not Guard.ALLOWED:
            return (_DENIED,)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            deadline = claim.received_at + REPLY_TTL
            if (row is None or row["org_id"] != org or now >= deadline
                    or not self._executor.supports_pin(chat, org)
                    or not ReplyQueue.complete_in_transaction(conn, now, claim, (
                        "Закрепление поставлено в очередь. Результат ещё не подтверждён; "
                        "VK сам управляет уведомлениями.",
                    ))):
                return
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, message_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'allow', 0, '[]', 'manual:pin_pending',
                           'manual', ?) RETURNING id""",
                (chat.bot_id, chat.chat_id, org, target.user_id, args.target.message_id, int(now)),
            ).fetchone()[0]
            SanctionIntent(
                claim.delivery_key, chat, org, target, actor=actor, message=args.target,
                audit=(event_id, "manual_pin"),
            ).persist(conn, now, deadline=deadline)

        await self._run(write)
        return ()

    async def rejoin(self, claim: InboxClaim, chat: ChatRef, event: MemberChange) -> bool:
        if (event is not claim.event or not matches_event(event, chat, claim.group_id)
                or claim.peer_id != chat.native_peer_id
                or not self._executor.supports_ban(chat) or not is_human(event.member_id)
                or type(event.occurred_at) is not int
                or not claim.received_at - REPLY_TTL < event.occurred_at <= claim.received_at):
            return False
        target = UserRef("vk", event.member_id)

        def candidate(conn: sqlite3.Connection, now: float):
            row = _chat(conn, chat)
            if (row is None or row["org_id"] is None or now >= event.occurred_at + REPLY_TTL
                    or not self._executor.supports_ban(chat)
                    or not join_stream_intact(conn, chat.bot_id)
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return None
            ban = active_ban(conn, now, chat, row["org_id"], target.user_id)
            if ban is None or not ban["created_at"] < event.occurred_at:
                return None
            return row["org_id"], ban["id"]

        scope = await self._run(candidate, write=False)
        if (scope is None or not await self._directory.verify_join(event, chat)
                or await self._directory.guard_target(chat, target, kick=True, rejoin=True)
                is not Guard.ALLOWED):
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if candidate(conn, now) != scope or not SQLiteInbox.finish_in_transaction(
                conn, now, claim,
            ):
                return False
            org_id, ban_id = scope
            event_id = conn.execute(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, message_id,
                                      verdict, score, findings_json, action, rule_id, created_at)
                   VALUES ('vk', ?, ?, ?, ?, ?, 'allow', 0, '[]', 'ban:rejoin_pending',
                           'manual', ?) RETURNING id""",
                (chat.bot_id, chat.chat_id, org_id, target.user_id, event.cmid, event.occurred_at),
            ).fetchone()[0]
            intent = SanctionIntent(claim.delivery_key, chat, org_id, target,
                                    audit=(event_id, "ban_rejoin"), ban_id=ban_id)
            intent.persist(conn, now, deadline=event.occurred_at + REPLY_TTL)
            return True

        return await self._run(write)


def guard_local(conn, now, chat, access, actor, target) -> bool:
    return (access != Access.MODERATOR or conn.execute(
        "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
        "AND role = 'moderator'",
        (chat.chat_id, actor),
    ).fetchone() is not None) and conn.execute(
        """SELECT 1 FROM immunities WHERE platform = 'vk' AND chat_id = ? AND user_id = ?
           AND "until" > ?""", (chat.chat_id, target, int(now)),
    ).fetchone() is None
