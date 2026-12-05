"""Админ-команды: режим, проверка текста и статистика."""

from __future__ import annotations

from types import SimpleNamespace

import aiosqlite
from aiogram.filters import CommandObject

from app.analysis.base import ActionHint, Category, Finding, Severity, aggregate
from app.db.repositories import Repositories
from app.handlers.commands import cmd_check, cmd_mode, cmd_stats
from app.texts import ru

CHAT_ID = -1001
USER_ID = 42


class FakeMessage:
    def __init__(self, chat_type: str = "supergroup") -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Тестовый чат")
        self.from_user = SimpleNamespace(id=USER_ID)
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


class FakeBot:
    def __init__(self, status: str = "administrator") -> None:
        self.status = status

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        return SimpleNamespace(status=self.status)


class FakeModeration:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def preview(self, text: str, *, chat: object) -> object:
        self.calls.append(text)
        finding = Finding(
            rule_id="test_rule",
            title="Тестовое правило",
            category=Category.SPAM,
            severity=Severity.HIGH,
            score=80,
            action_hint=ActionHint.BLOCK,
            detector="test",
        )
        return aggregate(
            (finding,),
            review_threshold=getattr(chat, "review_threshold", 30),
            block_threshold=getattr(chat, "block_threshold", 70),
        )


async def test_mode_requires_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_mode(  # type: ignore[arg-type]
        message,
        CommandObject(args="auto"),
        FakeBot(status="member"),
        repos,
    )

    assert message.answers == [ru.ADMIN_ONLY]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.mode == "review"


async def test_mode_switches_and_shows_current(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()
    bot = FakeBot()

    await cmd_mode(message, CommandObject(args="auto"), bot, repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.mode == "auto"
    assert "auto" in message.answers[-1]

    await cmd_mode(message, CommandObject(args=None), bot, repos)  # type: ignore[arg-type]
    assert "review-порог" in message.answers[-1].lower() or "Review-порог" in message.answers[-1]


async def test_mode_rejects_unknown_value(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_mode(  # type: ignore[arg-type]
        message,
        CommandObject(args="maybe"),
        FakeBot(),
        repos,
    )

    assert "maybe" in message.answers[-1]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.mode == "review"


async def test_mode_is_group_only(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    message = FakeMessage(chat_type="private")

    await cmd_mode(  # type: ignore[arg-type]
        message,
        CommandObject(args="auto"),
        FakeBot(),
        repos,
    )

    assert message.answers == [ru.GROUP_ONLY]


async def test_check_shows_verdict_without_actions(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()
    moderation = FakeModeration()

    await cmd_check(  # type: ignore[arg-type]
        message,
        CommandObject(args="спам и ссылка"),
        FakeBot(),
        repos,
        moderation,
    )

    assert moderation.calls == ["спам и ссылка"]
    assert "block" in message.answers[-1]
    assert "test_rule" in message.answers[-1]
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_check_requires_text(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_check(  # type: ignore[arg-type]
        message,
        CommandObject(args=None),
        FakeBot(),
        repos,
        FakeModeration(),
    )

    assert message.answers == [ru.CHECK_USAGE]


async def test_stats_counts_events_and_warnings(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.events.add(CHAT_ID, verdict="review", score=40, rule_id="spam_rule")
    await repos.events.add(CHAT_ID, verdict="block", score=80, rule_id="recr_rule")
    await repos.warnings.add(CHAT_ID, USER_ID, rule_id="spam_rule", ttl_seconds=3600)
    message = FakeMessage()

    await cmd_stats(message, FakeBot(), db, repos)  # type: ignore[arg-type]

    text = message.answers[-1]
    assert "Событий: <code>2</code>" in text
    assert "На проверку: <code>1</code>" in text
    assert "Заблокировано: <code>1</code>" in text
    assert "Активных варнов: <code>1</code>" in text
    assert "recr_rule" in text


async def test_stats_requires_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_stats(message, FakeBot(status="member"), db, repos)  # type: ignore[arg-type]

    assert message.answers == [ru.ADMIN_ONLY]
