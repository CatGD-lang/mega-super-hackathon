"""VK-only violation rating, sharing the Telegram scoring formula but not identity."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable
from html import escape
from pathlib import Path

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import _chat
from app.db.vk_storage.operations import Operation, SQLiteOperations, operation_key
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.rating import RatingSettings, Sanction, score
from app.texts import rating as texts
from app.vk.domain.commands import MAX_USER, NOT_FOUND, RatingSetting, TargetArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, is_human, matches_event
from app.vk.domain.presentation import actor_name, template
from app.vk.transport.events import IncomingMessage, MemberChange

JOIN_RATING_PREFIX = "vk-join-rating-v1:"
_JOIN_KEY = re.compile(r"(-[0-9]{16}):([1-9][0-9]{0,18}):([0-9]{1,19}):[a-f0-9]{64}")
_JOINS = {"chat_invite_user", "chat_invite_user_by_link"}


def _settings(conn: sqlite3.Connection, chat: ChatRef) -> RatingSettings | None:
    row = conn.execute(
        """SELECT COALESCE(r.lookup_enabled, 1), COALESCE(r.join_enabled, 0)
           FROM chats c LEFT JOIN rating_settings r USING (platform, chat_id)
           WHERE c.platform = 'vk' AND c.bot_id = ? AND c.chat_id = ? AND c.native_peer_id = ?
           AND c.peer_kind = 'conversation' AND c.enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id),
    ).fetchone()
    return RatingSettings(bool(row[0]), bool(row[1])) if row is not None else None


def _describe(settings: RatingSettings, available: bool) -> str:
    lookup = "включён" if settings.lookup else "выключен"
    join = "включён" if settings.join else "выключен"
    status = ("Показ только при первом подтверждённом наблюдении вступления."
              if available else "Доставка подтверждённых первых вступлений VK не поддерживается.")
    return template(texts.SETTINGS.format(lookup=lookup, join=join)) + "\n\n" + status


def _scores(
    conn: sqlite3.Connection, chat: ChatRef, org_id: int | None, user_id: int,
) -> tuple[str, ...]:
    # VK-wide is an intentional derived score, not a way to list another org's rows.
    columns = 'SELECT kind, created_at, "until", revoked_at FROM punishments '
    order = " ORDER BY created_at, id"
    local = score(Sanction(*row) for row in conn.execute(
        columns + "WHERE platform = 'vk' AND chat_id = ? AND org_id IS ? AND user_id = ?" + order,
        (chat.chat_id, org_id, user_id),
    ))
    overall = score(Sanction(*row) for row in conn.execute(
        columns + "WHERE platform = 'vk' AND user_id = ?" + order, (user_id,),
    ))
    return (template(texts.CARD.format(
        who=escape(actor_name(conn, chat, user_id)), local=local, overall=overall, platform=" VK",
    )),)


def _intact_generation(conn: sqlite3.Connection, bot_id: int) -> int | None:
    cursor = conn.execute(
        "SELECT generation FROM vk_poll_cursor WHERE group_id = ? AND ts IS NOT NULL "
        "AND gap_reason IS NULL", (bot_id,),
    ).fetchone()
    return cursor[0] if cursor is not None else None


class ChatRating(_SQLiteStore):
    def __init__(
        self, path: str | Path, *, bot_id: int, directory: Directory | None = None,
        join_stream: Callable[[ChatRef, int | None], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._bot_id = bot_id
        self._directory = directory
        self._join_stream = join_stream

    def _supports_join(self, chat: ChatRef, org_id: int | None) -> bool:
        return (chat.platform == "vk" and chat.bot_id == self._bot_id
                and chat.peer_kind == "conversation" and self._join_stream is not None
                and self._join_stream(chat, org_id) is True)

    def _matches(self, event: IncomingMessage, chat: ChatRef) -> bool:
        return (chat.peer_kind == "conversation" and matches_event(event, chat, self._bot_id)
                and is_human(event.native_author_id))

    async def lookup_enabled(self, event: IncomingMessage, chat: ChatRef) -> bool | None:
        if not self._matches(event, chat):
            return None
        settings = await self._run(lambda conn, now: _settings(conn, chat), write=False)
        return settings.lookup if settings is not None else None

    async def lookup(
        self, event: IncomingMessage, chat: ChatRef, args: TargetArgs,
        *, directory: Directory, expected_org: int | None,
    ) -> tuple[str, ...]:
        if not self._matches(event, chat):
            return ()
        target = args.target
        if not isinstance(target, UserRef) or target.platform != "vk":
            return ("Укажите VK ID или ответьте на сообщение участника.",)
        if type(target.user_id) is not int or not 0 < target.user_id <= MAX_USER:
            return (NOT_FOUND,)
        if args.member_hint and await directory.member(chat, target) is None:
            return (NOT_FOUND,)

        def read(conn: sqlite3.Connection, now: float) -> tuple[str, ...]:
            row = _chat(conn, chat)
            if row is None or row["org_id"] != expected_org:
                return ()
            settings = _settings(conn, chat)
            if settings is None or not settings.lookup:
                return (texts.DISABLED,)
            return _scores(conn, chat, expected_org, target.user_id)

        return await self._run(read, write=False)

    async def configure(
        self, claim: InboxClaim, chat: ChatRef, args: RatingSetting, *,
        expected_org: int | None = None,
    ) -> tuple[str, ...]:
        event = claim.event
        if (not isinstance(event, IncomingMessage) or claim.peer_id != chat.native_peer_id
                or claim.group_id != self._bot_id or not self._matches(event, chat)):
            return ()
        if args.key is None:
            def read(conn: sqlite3.Connection, now: float) -> tuple[str, ...]:
                row = _chat(conn, chat)
                settings = _settings(conn, chat)
                if row is None or row["org_id"] != expected_org or settings is None:
                    return ()
                return (_describe(settings, self._supports_join(chat, expected_org)),)

            return await self._run(read, write=False)
        column = {"lookup": "lookup_enabled", "join": "join_enabled"}[args.key]
        if type(args.enabled) is not bool:
            raise ValueError("Invalid VK rating switch")

        def write(conn: sqlite3.Connection, now: float) -> None:
            settings = _settings(conn, chat)
            row = _chat(conn, chat)
            if (settings is None or row is None or row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL):
                return
            effective = (RatingSettings(args.enabled, settings.join) if args.key == "lookup"
                         else RatingSettings(settings.lookup, args.enabled))
            notice = _describe(effective, self._supports_join(chat, expected_org))
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (notice,)):
                return
            conn.execute(
                f"""INSERT INTO rating_settings(platform, chat_id, {column}) VALUES ('vk', ?, ?)
                    ON CONFLICT(platform, chat_id) DO UPDATE SET {column} = excluded.{column}""",
                (chat.chat_id, int(args.enabled)),
            )

        await self._run(write)
        return ()

    async def observe_join(self, claim: InboxClaim, chat: ChatRef, event: MemberChange) -> bool:
        if (event is not claim.event or not matches_event(event, chat, claim.group_id)
                or claim.peer_id != chat.native_peer_id or event.action not in _JOINS
                or not is_human(event.member_id) or self._directory is None
                or type(event.occurred_at) is not int
                or not claim.received_at - REPLY_TTL < event.occurred_at <= claim.received_at):
            return False
        user = UserRef("vk", event.member_id)
        deadline = event.occurred_at + REPLY_TTL

        def candidate(conn: sqlite3.Connection, now: float) -> tuple[int, int] | None:
            row = _chat(conn, chat)
            generation = _intact_generation(conn, self._bot_id)
            if (row is None or row["org_id"] is None or generation is None or now >= deadline
                    or not self._supports_join(chat, row["org_id"])
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return None
            return row["org_id"], generation

        scope = await self._run(candidate, write=False)
        if (scope is None or not await self._directory.verify_join(event, chat)
                or await self._directory.member(chat, user) is None):
            return False

        def write(conn: sqlite3.Connection, now: float) -> bool:
            if candidate(conn, now) != scope or not SQLiteInbox.finish_in_transaction(
                conn, now, claim,
            ):
                return False
            first = conn.execute(
                "INSERT INTO rating_first_joins(platform, chat_id, user_id) VALUES ('vk', ?, ?) "
                "ON CONFLICT(platform, chat_id, user_id) DO NOTHING RETURNING user_id",
                (chat.chat_id, user.user_id),
            ).fetchone()
            settings = _settings(conn, chat)
            if first is not None and settings is not None and settings.join:
                org, generation = scope
                key = operation_key("join-rating", claim.delivery_key, "0", claim.peer_id)
                text = "Первое наблюдаемое подтверждённое вступление\n" + "\n".join(
                    _scores(conn, chat, org, user.user_id),
                )
                scoped_key = f"{JOIN_RATING_PREFIX}{chat.chat_id}:{org}:{generation}:{key}"
                SQLiteOperations.put_in_transaction(
                    conn, now, self._bot_id, scoped_key,
                    peer_id=claim.peer_id, method="messages.send", deadline=deadline,
                    max_attempts=1,
                    params={"peer_id": claim.peer_id, "message": text, "dont_parse_links": 1,
                            "disable_mentions": 1},
                )
            return True

        return await self._run(write)

    def join_notice_in_scope(self, conn: sqlite3.Connection, now: float, op: Operation) -> bool:
        if (op.group_id != self._bot_id or op.method != "messages.send" or now >= op.deadline
                or not op.operation_key.startswith(JOIN_RATING_PREFIX)):
            return False
        match = _JOIN_KEY.fullmatch(op.operation_key[len(JOIN_RATING_PREFIX):])
        if match is None:
            return False
        ids = tuple(map(int, match.groups()))
        try:
            chat = ChatRef("vk", ids[0], op.group_id, op.peer_id, "conversation")
        except ValueError:
            return False
        row = _chat(conn, chat)
        settings = _settings(conn, chat)
        return (self._supports_join(chat, ids[1]) and row is not None and row["org_id"] == ids[1]
                and settings is not None and settings.join
                and _intact_generation(conn, op.group_id) == ids[2])
