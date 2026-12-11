"""Команды и membership без Telegram: фейковое сообщение и фейковый бот."""

from __future__ import annotations

from types import SimpleNamespace

import aiosqlite

from app import __version__
from app.db.repositories import Repositories
from app.handlers.commands import cmd_health, cmd_help, cmd_id, cmd_ping, cmd_start
from app.handlers.membership import on_bot_membership
from app.texts import ru


class FakeMessage:
    def __init__(
        self,
        chat_id: int = -1001,
        chat_type: str = "supergroup",
        user_id: int | None = 42,
    ) -> None:
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.from_user = SimpleNamespace(id=user_id) if user_id is not None else None
        self.answers: list[str] = []
        self.last_kwargs: dict[str, object] = {}

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)
        self.last_kwargs = kwargs


class FakeBot:
    def __init__(self) -> None:
        self.id = 999
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
        self.sent.append((chat_id, text))


async def test_start_and_help() -> None:
    message = FakeMessage()
    await cmd_start(message)
    assert __version__ in message.answers[0]
    assert "Бот модерации" in message.answers[0]

    await cmd_help(message)
    assert "/id" in message.answers[1]
    assert "/health" in message.answers[1]


async def test_start_in_private_shows_portal(db: aiosqlite.Connection) -> None:
    """В личке /start — это вход в панель: Telegram ID и кнопки организаций."""
    message = FakeMessage(chat_type="private", user_id=42)
    await cmd_start(message)
    text = message.answers[0]
    assert "42" in text
    assert "Щит-Контур" in text
    markup = message.last_kwargs["reply_markup"]
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "portal:create",
        "portal:code",
    ]


async def test_ping_and_id() -> None:
    message = FakeMessage(chat_id=-1001, user_id=42)
    await cmd_ping(message)
    assert message.answers == [ru.PONG]

    await cmd_id(message)
    assert "-1001" in message.answers[1]
    assert "42" in message.answers[1]
    assert "supergroup" in message.answers[1]


async def test_health_ok(db: aiosqlite.Connection) -> None:
    message = FakeMessage()
    await cmd_health(message, db)
    assert "ok" in message.answers[0]
    assert "Чатов" in message.answers[0]


async def test_health_reports_db_failure() -> None:
    class BrokenDB:
        def execute(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("db is down")

    message = FakeMessage()
    await cmd_health(message, BrokenDB())  # type: ignore[arg-type]
    assert message.answers == [ru.HEALTH_FAIL]


async def test_membership_add_and_remove(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    chat = SimpleNamespace(id=-1001, title="Тестовый чат")
    owner = SimpleNamespace(id=42, is_bot=False)

    added = SimpleNamespace(
        chat=chat,
        from_user=owner,
        old_chat_member=SimpleNamespace(status="left"),
        new_chat_member=SimpleNamespace(user=SimpleNamespace(id=bot.id), status="member"),
    )
    await on_bot_membership(added, bot, repos, db)  # type: ignore[arg-type]

    stored = await repos.chats.get(-1001)
    assert stored is not None
    assert stored.enabled is True
    assert bot.sent and bot.sent[0][0] == -1001
    # Добавивший бота записан как владелец-кандидат: организация появится позже.
    row = await (
        await db.execute("SELECT added_by, org_id FROM chats WHERE chat_id = -1001")
    ).fetchone()
    assert row["added_by"] == 42
    assert row["org_id"] is None

    removed = SimpleNamespace(
        chat=chat,
        from_user=owner,
        old_chat_member=SimpleNamespace(status="member"),
        new_chat_member=SimpleNamespace(user=SimpleNamespace(id=bot.id), status="kicked"),
    )
    await on_bot_membership(removed, bot, repos, db)  # type: ignore[arg-type]
    stored = await repos.chats.get(-1001)
    assert stored is not None
    assert stored.enabled is False


async def test_membership_ignores_other_users(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    event = SimpleNamespace(
        chat=SimpleNamespace(id=-1001, title="Чат"),
        from_user=SimpleNamespace(id=42, is_bot=False),
        old_chat_member=SimpleNamespace(status="left"),
        new_chat_member=SimpleNamespace(user=SimpleNamespace(id=1), status="member"),
    )
    await on_bot_membership(event, bot, repos, db)  # type: ignore[arg-type]
    assert await repos.chats.get(-1001) is None
