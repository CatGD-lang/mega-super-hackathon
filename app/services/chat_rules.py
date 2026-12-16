"""Правила чата (``/rules``, ``/setrules``): один текст на чат в ``chat_rules``.

Публичный :class:`RulesRepository` — историческая SQLite-реализация узкого
backend-neutral порта :class:`RulesStore`. PostgreSQL-реализацию
(``app.db.pg.chat_rules.PgChatRulesStore``) инжектируют напрямую вместо неё:
оба класса структурно выполняют один и тот же протокол.
"""

from __future__ import annotations

import time
from html import escape
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import urlsplit

import aiosqlite

# Лимит с запасом до 4096 символов сообщения Telegram: к тексту добавляется заголовок.
RULES_MAX_LENGTH = 2000
CLEAR_WORDS = frozenset({"off", "clear", "выкл", "сброс"})
_FORMATTING_TAGS = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "strike",
        "del",
        "tg-spoiler",
        "code",
        "pre",
        "blockquote",
    }
)


class _RulesHTMLParser(HTMLParser):
    """Rebuild only the subset of HTML that the Bot API can display."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.stack: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(escape(data, quote=False))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a" and len(attrs) == 1 and attrs[0][0] == "href":
            href = attrs[0][1] or ""
            url = urlsplit(href)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or any(char.isspace() or not char.isprintable() for char in href)
            ):
                raise ValueError("Invalid link")
            markup = f'<a href="{escape(href)}">'
        elif tag in _FORMATTING_TAGS and not attrs:
            markup = f"<{tag}>"
        else:
            raise ValueError("Unsupported HTML tag or attributes")

        if tag in {"a", "blockquote"} and tag in self.stack:
            raise ValueError("Invalid nested tag")
        if any(parent in {"code", "pre"} for parent in self.stack) or (
            tag in {"code", "pre"} and self.stack
        ):
            raise ValueError("Code and pre must not be nested with other tags")
        self.stack.append(tag)
        self.parts.append(markup)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack.pop() != tag:
            raise ValueError("Unbalanced HTML tags")
        self.parts.append(f"</{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raise ValueError("Use paired tags and actual line breaks")

    def handle_comment(self, data: str) -> None:
        raise ValueError("Unsupported HTML comment")

    handle_decl = unknown_decl = handle_pi = handle_comment


def render_rules_html(text: str) -> str:
    """Sanitize Telegram HTML, escaping text and rejecting malformed markup."""
    parser = _RulesHTMLParser()
    parser.feed(text)
    parser.close()
    if parser.stack:
        raise ValueError("Unclosed HTML tag")
    return "".join(parser.parts)


def normalize_text(text: str) -> str:
    """Обрезать и проверить текст правил; общая валидация обоих бэкендов."""
    body = text.strip()
    if not body:
        raise ValueError("текст правил пуст: для очистки используй clear()")
    if len(body) > RULES_MAX_LENGTH:
        raise ValueError(f"правила длиннее {RULES_MAX_LENGTH} символов")
    return body


def timestamp(now: int | None = None) -> int:
    """Unix-секунды; ``now`` прокидывается явно, чтобы тесты морозили время."""
    return int(time.time()) if now is None else int(now)


class RulesStore(Protocol):
    """Узкий порт хранения правил: ровно то, что нужно обработчикам."""

    async def get(self, chat_id: int) -> str | None: ...

    async def set(
        self,
        chat_id: int,
        text: str,
        *,
        updated_by: int | None = None,
        now: int | None = None,
    ) -> None: ...

    async def clear(self, chat_id: int) -> bool: ...


class RulesRepository:
    """SQLite-реализация порта (legacy): соединением владеет вызывающий, commit — здесь."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int) -> str | None:
        async with self.conn.execute(
            "SELECT text FROM chat_rules WHERE platform = 'telegram' AND chat_id = ?", (chat_id,)
        ) as cur:
            row = await cur.fetchone()
        return row["text"] if row else None

    async def set(
        self,
        chat_id: int,
        text: str,
        *,
        updated_by: int | None = None,
        now: int | None = None,
    ) -> None:
        body = normalize_text(text)
        await self.conn.execute(
            """
            INSERT INTO chat_rules(platform, chat_id, text, updated_by, updated_at)
            VALUES ('telegram', ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id) DO UPDATE SET
                text = excluded.text,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (chat_id, body, updated_by, timestamp(now)),
        )
        await self.conn.commit()

    async def clear(self, chat_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM chat_rules WHERE platform = 'telegram' AND chat_id = ?", (chat_id,)
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


__all__ = [
    "CLEAR_WORDS",
    "RULES_MAX_LENGTH",
    "RulesRepository",
    "RulesStore",
    "normalize_text",
    "timestamp",
]
