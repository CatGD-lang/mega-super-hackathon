"""Render shared Telegram interface templates as VK text, not Telegram HTML."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from html import escape, unescape

from app.db.vk_storage.scoped import ChatRef
from app.texts import ru, status
from app.utils.punishment_pages import render_punishment_pages

_TAGS = re.compile(r"</?(?:b|i|u|s|code|pre|blockquote)>|<a href=\"[^\"]*\">|</a>", re.I)
_VK_MARKUP = re.compile(r"\[(?=[^\[\]\n|]{1,255}\|[^\[\]\n]+\])")


def plain(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "".join(
        ch for ch in text if ch in "\n\u200d" or not unicodedata.category(ch).startswith("C")
    )
    return _VK_MARKUP.sub("［", text)


def template(html: str) -> str:
    """Only use for trusted templates with HTML-escaped dynamic fields."""
    return plain(unescape(_TAGS.sub("", html)))


def actor_name(conn: sqlite3.Connection, chat: ChatRef, user_id: int) -> str:
    row = conn.execute(
        "SELECT full_name FROM seen_users WHERE platform = 'vk' AND chat_id = ? AND user_id = ?",
        (chat.chat_id, user_id),
    ).fetchone()
    return (" ".join(row[0].split())[:100] if row and row[0] else "") or f"VK ID {user_id}"


def reason_clause(escaped_reason: str) -> str:
    return ru.MANUAL_REASON.format(reason=escaped_reason) if escaped_reason else ""


def date(value: int | None, fmt: str = status.STATUS_DATE_FORMAT) -> str:
    if value is not None:
        try:
            return datetime.fromtimestamp(value, UTC).strftime(fmt)
        except (OverflowError, OSError, ValueError):
            pass
    return status.STATUS_UNKNOWN_DATE


def member_card(
    name: str, user_id: int, joined: int | None, warnings: int, limit: int,
    measures: list[tuple[str, int | None]], *, command: str, self_view: bool = False,
) -> list[str]:
    who = escape(name or f"VK ID {user_id}")
    parts = []
    for kind, until in measures:
        label = status.KIND_LABELS.get(kind, "неизвестное ограничение")
        if command == "me":
            term = ru.STATUS_UNTIL.format(time=date(until)) if until else ru.STATUS_FOREVER
        else:
            term = status.STATUS_UNTIL.format(date=date(until)) if until else status.STATUS_FOREVER
        parts.append(status.STATUS_PUNISHMENT.format(kind=label, until=term))

    def render(punishments: str) -> str:
        if command == "me":
            return ru.STATUS.format(
                title=ru.STATUS_SELF if self_view else ru.STATUS_OTHER.format(who=who),
                joined=date(joined, "%d.%m.%Y") if joined is not None else ru.STATUS_UNKNOWN,
                warnings=warnings, limit=limit, punishments=punishments,
            )
        return status.STATUS_CARD.replace("Telegram ID", "VK ID").format(
            who=who, user_id=user_id, joined=date(joined), warns=warnings, punishments=punishments,
        )

    return [template(page) for page in render_punishment_pages(
        render, parts or [status.STATUS_NO_PUNISHMENTS],
    )]
