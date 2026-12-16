"""VK-only violation rating, sharing the Telegram scoring formula but not identity."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.rating import RatingSettings, Sanction, score
from app.vk.domain.commands import RatingSetting, TargetArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import is_human, matches_event
from app.vk.transport.events import IncomingMessage


def _settings(conn: sqlite3.Connection, chat: ChatRef) -> RatingSettings | None:
    row = conn.execute(
        """SELECT COALESCE(r.lookup_enabled, 1), COALESCE(r.join_enabled, 0)
           FROM chats c LEFT JOIN rating_settings r USING (platform, chat_id)
           WHERE c.platform = 'vk' AND c.bot_id = ? AND c.chat_id = ? AND c.native_peer_id = ?
           AND c.peer_kind = 'conversation' AND c.enabled = 1""",
        (chat.bot_id, chat.chat_id, chat.native_peer_id),
    ).fetchone()
    return RatingSettings(bool(row[0]), bool(row[1])) if row is not None else None


def _describe(settings: RatingSettings) -> str:
    lookup = "включён" if settings.lookup else "выключен"
    join = "включён" if settings.join else "выключен"
    return (f"Запрос рейтинга: {lookup}. Показ при первом вступлении: {join} в настройках. "
            "Доставка подтверждённых первых вступлений VK пока не поддерживается.")


class ChatRating(_SQLiteStore):
    def __init__(
        self, path: str | Path, *, bot_id: int, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._bot_id = bot_id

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
    ) -> tuple[str, ...]:
        if not self._matches(event, chat):
            return ()

        def read(conn: sqlite3.Connection, now: float) -> tuple[str, ...]:
            settings = _settings(conn, chat)
            if settings is None or not settings.lookup:
                return ("Запрос рейтинга в этой беседе выключен.",)
            target = args.target
            if not isinstance(target, UserRef) or target.platform != "vk":
                return ("Укажите VK ID или ответьте на сообщение участника.",)
            if not is_human(target.user_id):
                return ("Не удалось определить участника в этой беседе.",)
            # VK-wide is an intentional derived score, not a way to list another org's rows.
            columns = 'SELECT kind, created_at, "until", revoked_at FROM punishments '
            order = " ORDER BY created_at, id"
            local = score(Sanction(*row) for row in conn.execute(
                columns + "WHERE platform = 'vk' AND chat_id = ? AND user_id = ?" + order,
                (chat.chat_id, target.user_id),
            ))
            overall = score(Sanction(*row) for row in conn.execute(
                columns + "WHERE platform = 'vk' AND user_id = ?" + order, (target.user_id,),
            ))
            return (f"Рейтинг нарушений · VK ID {target.user_id}", f"В этой беседе: {local:g}/100",
                    f"По беседам VK: {overall:g}/100", "В расчёте только записанные меры VK.")

        return await self._run(read, write=False)

    async def configure(
        self, claim: InboxClaim, chat: ChatRef, args: RatingSetting,
    ) -> tuple[str, ...]:
        event = claim.event
        if (not isinstance(event, IncomingMessage) or claim.peer_id != chat.native_peer_id
                or claim.group_id != self._bot_id or not self._matches(event, chat)):
            return ()
        if args.key is None:
            settings = await self._run(lambda conn, now: _settings(conn, chat), write=False)
            return (_describe(settings),) if settings is not None else ()
        column = {"lookup": "lookup_enabled", "join": "join_enabled"}[args.key]
        if type(args.enabled) is not bool:
            raise ValueError("Invalid VK rating switch")

        def write(conn: sqlite3.Connection, now: float) -> None:
            settings = _settings(conn, chat)
            if settings is None or now >= claim.received_at + REPLY_TTL:
                return
            effective = (RatingSettings(args.enabled, settings.join) if args.key == "lookup"
                         else RatingSettings(settings.lookup, args.enabled))
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (_describe(effective),)):
                return
            conn.execute(
                f"""INSERT INTO rating_settings(platform, chat_id, {column}) VALUES ('vk', ?, ?)
                    ON CONFLICT(platform, chat_id) DO UPDATE SET {column} = excluded.{column}""",
                (chat.chat_id, int(args.enabled)),
            )

        await self._run(write)
        return ()
