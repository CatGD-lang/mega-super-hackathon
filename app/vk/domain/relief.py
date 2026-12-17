"""Lift only local VK measures. Never change VK permissions or re-invite users."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from html import escape
from pathlib import Path

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.immunity import IMMUNITY_SECONDS
from app.services.strikes import format_duration
from app.texts import rollback, ru
from app.vk.domain.commands import NOT_FOUND, TargetArgs, _date
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, is_human
from app.vk.domain.presentation import actor_name, template

_TARGETED = {"un": ("mute",), "unmute": ("mute",), "unban": ("ban",)}
_WINDOWED = {"unmuteall": ("mute",), "unbanall": ("ban",), "rollback": ("mute", "ban")}
COMMANDS = frozenset(_TARGETED | _WINDOWED)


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
                    f'AND ("until" IS NULL OR "until" > ?) AND {where} RETURNING user_id',
                    (stamp, chat.chat_id, expected_org, kind, stamp, value),
                )
                counts.append(len({row[0] for row in revoked}))
            who = escape(actor_name(conn, chat, uid)) if uid is not None else ""
            lines = []
            if name == "un":
                (until,) = conn.execute(
                    """INSERT INTO immunities(platform, chat_id, user_id, until, granted_by,
                                              created_at)
                       VALUES ('vk', ?, ?, ?, ?, ?)
                       ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                         until=MAX(immunities.until, excluded.until),
                          granted_by=excluded.granted_by, created_at=excluded.created_at
                       RETURNING until""",
                    (chat.chat_id, uid, stamp + IMMUNITY_SECONDS, actor_id, stamp),
                ).fetchone()
                lines.append(ru.UN_GRANTED.format(who=who, minutes=IMMUNITY_SECONDS // 60,
                                                  until=_date(until)).replace(
                    "Защита не распространяется на запрещённые ссылки.",
                    "Защита действует в этой беседе VK.",
                ))
                if counts[0]:
                    lines.append(ru.UN_LIFTED.format(who=who))
            elif name == "unmute":
                lines.append(("🔊 С {who} снят локальный запрет писать." if counts[0] else
                              "У {who} нет действующего запрета писать.").format(who=who))
            elif name == "unban":
                lines.append(("🟢 С {who} снята локальная блокировка." if counts[0] else
                              "У {who} нет действующей блокировки.").format(who=who))
            else:
                period = format_duration(window)
                for kind, count in zip(kinds, counts, strict=True):
                    done, empty = ((rollback.ROLLBACK_MUTE_DONE, rollback.ROLLBACK_MUTE_NONE)
                                   if kind == "mute" else
                                   (rollback.ROLLBACK_BAN_DONE, rollback.ROLLBACK_BAN_NONE))
                    if name != "rollback" or count:
                        lines.append((done if count else empty).format(period=period, count=count))
                if not lines:
                    lines.append(rollback.ROLLBACK_NONE.format(period=period))
            if any(counts):
                lines.append("Сняты только локальные меры; права и состав беседы VK не изменены.")
            reply = template("\n".join(lines))
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (reply,)):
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
