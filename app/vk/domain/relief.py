"""Lift only local VK measures. Never change VK permissions or re-invite users."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.immunity import IMMUNITY_SECONDS
from app.vk.domain.commands import NOT_FOUND, TargetArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, is_human

_TARGETED = {"un": ("mute",), "unmute": ("mute",), "unban": ("ban",)}
_WINDOWED = {"unmuteall": ("mute",), "unbanall": ("ban",), "rollback": ("mute", "ban")}
COMMANDS = frozenset(_TARGETED | _WINDOWED)
_LABEL = {"mute": "Локальные муты", "ban": "Локальные баны"}


class Relief(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory = directory

    async def apply(
        self, claim: InboxClaim, chat: ChatRef, name: str, args: object, *,
        expected_org: int | None,
    ) -> tuple[str, ...]:
        actor_id = claim.event.native_author_id
        if not _check_message(claim, chat) or not is_human(actor_id) or name not in COMMANDS:
            return ()
        actor = UserRef("vk", actor_id)
        target = None
        window = None
        if name in _TARGETED:
            target = args.target if isinstance(args, TargetArgs) else None
            if (not isinstance(target, UserRef) or target.platform != "vk"
                    or not is_human(target.user_id)):
                return (NOT_FOUND,)
            if name == "un":
                member = await self._directory.member(chat, target)
                if member is None or member.is_message_request:
                    return (NOT_FOUND,)
            kinds = _TARGETED[name]
            minimum = Access.MODERATOR
        else:
            if type(args) is not int or args <= 0:
                return ()
            window = args
            kinds = _WINDOWED[name]
            minimum = Access.ADMIN

        access = await self._directory.conversation_access(chat, actor)
        if access < minimum:
            return ("Не удалось подтвердить права в исходной беседе VK.",)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return
            if access == Access.MODERATOR and conn.execute(
                "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
                "AND role = 'moderator'", (chat.chat_id, actor_id),
            ).fetchone() is None:
                return

            stamp = int(now)
            uid = target.user_id if target is not None else None
            where, value = (("user_id = ?", uid) if window is None
                            else ("created_at >= ?", stamp - window))
            counts = []
            for kind in kinds:
                revoked = conn.execute(
                    "UPDATE punishments SET revoked_at = ? WHERE platform = 'vk' AND chat_id = ? "
                    "AND org_id IS ? AND kind = ? AND effect = 'emulated' AND revoked_at IS NULL "
                    f'AND ("until" IS NULL OR "until" > ?) AND {where}',
                    (stamp, chat.chat_id, expected_org, kind, stamp, value),
                ).rowcount
                counts.append(revoked)
            lines = [f"{_LABEL[kind]}: завершено записей — {count}."
                     for kind, count in zip(kinds, counts, strict=True)]
            if name == "un":
                conn.execute(
                    """INSERT INTO immunities(platform, chat_id, user_id, until, granted_by,
                                              created_at)
                       VALUES ('vk', ?, ?, ?, ?, ?)
                       ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                         until=MAX(immunities.until, excluded.until),
                         granted_by=excluded.granted_by, created_at=excluded.created_at""",
                    (chat.chat_id, uid, stamp + IMMUNITY_SECONDS, actor_id, stamp),
                )
                lines.insert(0, "Иммунитет от автомодерации выдан минимум на 5 минут.")
            lines.append("Права и состав беседы VK не изменены.")
            if not ReplyQueue.complete_in_transaction(conn, now, claim, ("\n".join(lines),)):
                raise RuntimeError("VK relief lost its inbox fence")
            if name == "un" or any(counts):
                conn.execute(
                    """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, verdict,
                                          score, findings_json, action, rule_id, created_at)
                       VALUES ('vk', ?, ?, ?, ?, 'allow', 0, '[]', ?, 'manual', ?)""",
                    (chat.bot_id, chat.chat_id, expected_org, uid, f"manual:{name}", stamp),
                )

        await self._run(write)
        return ()
