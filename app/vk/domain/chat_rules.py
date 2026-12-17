"""Chat rules for VK use the shared validator and a plain-text presentation."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path

from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.scoped import ChatRef
from app.services.chat_rules import RULES_MAX_LENGTH, normalize_text, render_rules_html
from app.texts import ru
from app.vk.domain.commands import render_plain
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import is_human, matches_event
from app.vk.domain.presentation import template
from app.vk.transport.events import IncomingMessage


class _PlainRules(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.link: str | None = None

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.link = dict(attrs).get("href")
        elif tag in {"blockquote", "pre"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.link is not None:
            self.parts.append(f" ({self.link})")
            self.link = None
        elif tag in {"blockquote", "pre"}:
            self.parts.append("\n")


def _render(body: str) -> tuple[str, ...]:
    parser = _PlainRules()
    parser.feed(render_rules_html(body))
    parser.close()
    title = template(ru.RULES_SHOW).replace("Правила этой группы", "Правила этой беседы")
    return render_plain((title.format(text="".join(parser.parts).strip()),))


class ChatRules(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    async def get(
        self, chat: ChatRef, group_id: int, *, status_only: bool = False,
    ) -> tuple[str, ...]:
        if chat.platform != "vk" or chat.bot_id != group_id or chat.peer_kind != "conversation":
            return ()

        def read(conn: sqlite3.Connection, now: float) -> tuple[str, ...]:
            row = conn.execute(
                """SELECT r.text FROM chat_rules r JOIN chats c USING (platform, chat_id)
                   WHERE c.platform = 'vk' AND c.chat_id = ? AND c.bot_id = ?
                   AND c.native_peer_id = ? AND c.peer_kind = 'conversation' AND c.enabled = 1""",
                (chat.chat_id, group_id, chat.native_peer_id),
            ).fetchone()
            if status_only:
                current = (ru.SETRULES_CURRENT_NONE if row is None else
                           ru.SETRULES_CURRENT_SET.format(length=len(row["text"])))
                usage = ru.SETRULES_USAGE.split("\n\nОформление:", 1)[0].format(
                    limit=RULES_MAX_LENGTH,
                )
                return (template(usage) + "\n\nОформление VK: текст и переносы строк. "
                        "Чтобы убрать правила, отправьте /setrules off.\n\n"
                        f"Сейчас: {current}.",)
            return (ru.RULES_EMPTY,) if row is None else _render(row["text"])

        return await self._run(read, write=False)

    async def change(
        self, claim: InboxClaim, chat: ChatRef, body: str | None, *, expected_org: int | None,
    ) -> None:
        event = claim.event
        if (
            not isinstance(event, IncomingMessage) or claim.peer_id != chat.native_peer_id
            or not matches_event(event, chat, claim.group_id)
            or not is_human(event.native_author_id) or chat.peer_kind != "conversation"
        ):
            return
        if body is not None:
            body = normalize_text(body)
            render_rules_html(body)
        def write(conn: sqlite3.Connection, now: float) -> None:
            if now >= claim.received_at + REPLY_TTL or conn.execute(
                """SELECT 1 FROM chats WHERE platform = 'vk' AND chat_id = ? AND bot_id = ?
                   AND native_peer_id = ? AND peer_kind = 'conversation' AND enabled = 1
                   AND org_id IS ?""",
                (chat.chat_id, chat.bot_id, chat.native_peer_id, expected_org),
            ).fetchone() is None:
                return
            if body is None:
                row = conn.execute(
                    "SELECT 1 FROM chat_rules WHERE platform = 'vk' AND chat_id = ?",
                    (chat.chat_id,),
                ).fetchone()
                message = ru.SETRULES_NOTHING if row is None else ru.SETRULES_CLEARED
            else:
                message = template(ru.SETRULES_SET.format(length=len(body)))
            if not ReplyQueue.complete_in_transaction(conn, now, claim, (message,)):
                return
            if body is None:
                conn.execute(
                    "DELETE FROM chat_rules WHERE platform = 'vk' AND chat_id = ?", (chat.chat_id,),
                )
            else:
                conn.execute(
                    """INSERT INTO chat_rules(platform, chat_id, text, updated_by, updated_at)
                       VALUES ('vk', ?, ?, ?, ?) ON CONFLICT(platform, chat_id) DO UPDATE SET
                       text = excluded.text, updated_by = excluded.updated_by,
                       updated_at = excluded.updated_at""",
                    (chat.chat_id, body, event.native_author_id, int(now)),
                )

        await self._run(write)
