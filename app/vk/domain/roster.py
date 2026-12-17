"""Atomic VK whitelist and product staff mutations with scoped audit."""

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
from app.texts import ru
from app.vk.domain.commands import MAX_USER, NOT_FOUND, ROLE_LABELS, NickTarget, TargetArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, is_human
from app.vk.domain.presentation import actor_name, template


class Roster(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory = directory

    async def change(
        self, claim: InboxClaim, chat: ChatRef, name: str, args: TargetArgs, *,
        expected_org: int | None, access: Access,
    ) -> tuple[str, ...]:
        actor, target = claim.event.native_author_id, args.target
        if not _check_message(claim, chat) or not is_human(actor):
            return ()
        if isinstance(target, NickTarget):
            return ("Ник не подтверждён однозначно. Укажите VK ID или ответьте на сообщение.",)
        is_staff = name in {"staffadd", "staffdel"}
        if not isinstance(target, UserRef) or target.platform != "vk" or (
            not is_human(target.user_id) and (is_staff or not -MAX_USER <= target.user_id < 0)
        ):
            return (NOT_FOUND,)
        if name == "staffadd" and await self._directory.member(chat, target) is None:
            return (NOT_FOUND,)
        if (is_staff and access is not Access.ADMIN or not is_staff
                and (name != "wl" or args.operation not in {"add", "remove"}
                     or access < Access.MODERATOR)):
            return ()

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return
            if access is Access.MODERATOR and conn.execute(
                "SELECT 1 FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ? "
                "AND role = 'moderator'", (chat.chat_id, actor),
            ).fetchone() is None:
                return
            scope = (chat.chat_id, target.user_id)
            stamp = int(now)
            if is_staff:
                who = escape(actor_name(conn, chat, target.user_id))
                text, action = _staff(conn, scope, name, args.operation, actor, stamp, who=who)
                if action is not None:
                    conn.execute(
                        """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id,
                                              verdict, score, findings_json, action,
                                              rule_id, created_at)
                           VALUES ('vk', ?, ?, ?, ?, 'allow', 0, '[]', ?, ?, ?)""",
                        (chat.bot_id, chat.chat_id, expected_org, target.user_id,
                         f"staff:{action}", f"staff_{action}", stamp),
                    )
            else:
                text = _whitelist(conn, scope, args.operation, actor, stamp)
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (text,)):
                # The inbox predicate is stable inside this write transaction.
                raise RuntimeError("VK roster lost its inbox fence")

        await self._run(write)
        return ()


def _staff(
    conn: sqlite3.Connection, scope: tuple[int, int], name: str, role: str | None,
    actor: int, stamp: int, *, who: str,
) -> tuple[str, str | None]:
    if name == "staffdel":
        removed = conn.execute(
            "DELETE FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ?", scope,
        ).rowcount
        if not removed:
            return template(ru.STAFF_NOT_FOUND.format(who=who)), None
        return template(ru.STAFF_REMOVED.format(who=who)) + " Права VK не изменены.", "remove"

    assert role in ROLE_LABELS
    before = conn.execute(
        "SELECT role FROM staff WHERE platform = 'vk' AND chat_id = ? AND user_id = ?", scope,
    ).fetchone()
    if before is not None and before[0] == role:
        return template(ru.STAFF_SAME.format(who=who, role=ROLE_LABELS[role])), None
    conn.execute(
        """INSERT INTO staff(platform, chat_id, user_id, role, added_by, created_at)
           VALUES ('vk', ?, ?, ?, ?, ?)
           ON CONFLICT(platform, chat_id, user_id) DO UPDATE
           SET role = excluded.role, added_by = excluded.added_by""",
        (*scope, role, actor, stamp),
    )
    text, action = (ru.STAFF_ADDED, "added") if before is None else (ru.STAFF_CHANGED, "changed")
    return template(text.format(who=who, role=ROLE_LABELS[role])), action


def _whitelist(
    conn: sqlite3.Connection, scope: tuple[int, int], operation: str | None, actor: int, stamp: int,
) -> str:
    if operation == "add":
        added = conn.execute(
            """INSERT INTO whitelist(platform, chat_id, user_id, added_by, created_at)
               VALUES ('vk', ?, ?, ?, ?) ON CONFLICT(platform, chat_id, user_id) DO NOTHING""",
            (*scope, actor, stamp),
        ).rowcount
        text = ru.WL_ADDED if added else ru.WL_EXISTS
        return template(text.format(user_id=scope[1]))
    removed = conn.execute(
        "DELETE FROM whitelist WHERE platform = 'vk' AND chat_id = ? AND user_id = ?", scope,
    ).rowcount
    text = ru.WL_REMOVED if removed else ru.WL_NOT_FOUND
    return template(text.format(user_id=scope[1]))
