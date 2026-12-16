"""Хендлеры ручной модерации: права вызова, цель, ответы и запись в БД."""

from __future__ import annotations

import time
from html import escape
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject

from app.commands import Access, get_spec
from app.db.repositories import Repositories
from app.handlers.manual import (
    cmd_ban,
    cmd_dm,
    cmd_kick,
    cmd_mute,
    cmd_unban,
    cmd_unmute,
    cmd_unwarn,
    cmd_warn,
)
from app.services.actions import ActionKind
from app.services.telegram_executor import MUTE_PERMISSIONS
from app.texts import ru

CHAT_ID = -1001
MODERATOR = 1
BOT_ID = 999
USER = 5
MOD = Access.MODERATOR


class FakeMessage:
    def __init__(
        self,
        text: str,
        *,
        chat_type: str = "supergroup",
        reply_user: SimpleNamespace | None = None,
        entities: list[object] | None = None,
        sender_chat_id: int | None = None,
        reply_id: int = 40,
    ) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Чат")
        self.from_user = SimpleNamespace(id=MODERATOR)
        self.sender_chat = SimpleNamespace(id=sender_chat_id) if sender_chat_id else None
        self.text = text
        self.entities = entities
        self.message_id = 100
        self.reply_to_message = (
            SimpleNamespace(from_user=reply_user, message_id=reply_id, forum_topic_created=None)
            if reply_user is not None
            else None
        )
        self.answers: list[str] = []

    @property
    def args(self) -> str:
        parts = self.text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else ""

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


class FakeBot:
    def __init__(self, *, caller_status: str = "administrator") -> None:
        self.id = BOT_ID
        self.statuses: dict[int, str] = {MODERATOR: caller_status}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.delete_errors: list[Exception | None] = []

    def of(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(a, k) for method, a, k in self.calls if method == name]

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        if user_id == BOT_ID:
            return SimpleNamespace(
                status="administrator", can_restrict_members=True, can_delete_messages=True
            )
        return SimpleNamespace(status=self.statuses.get(user_id, "member"))

    async def restrict_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("restrict_chat_member", args, kwargs))
        return True

    async def ban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("ban_chat_member", args, kwargs))
        return True

    async def unban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("unban_chat_member", args, kwargs))
        return True

    async def delete_message(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("delete_message", args, kwargs))
        if self.delete_errors:
            error = self.delete_errors.pop(0)
            if error is not None:
                raise error
        return True

    async def get_chat(self, chat_id: int) -> object:
        return SimpleNamespace(permissions=None)

    def mutating(self) -> list[str]:
        return [name for name, _, _ in self.calls]


class FakeExecutor:
    def __init__(self) -> None:
        self.actions: list[Any] = []

    async def execute(self, action: Any) -> None:
        self.actions.append(action)


def user(user_id: int = USER, username: str | None = "bob", name: str = "Боб") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=username, full_name=name)


async def run(
    handler: Any,
    message: FakeMessage,
    repos: Repositories,
    bot: FakeBot,
    *,
    access: Access | None = MOD,
    moderation: object | None = None,
) -> None:
    command = CommandObject(args=message.args or None)
    if handler is cmd_dm:
        await handler(message, bot, repos, moderation, access)
    else:
        await handler(message, command, bot, repos, moderation, access)


# --- права вызова ------------------------------------------------------------

COMMANDS = {
    "mute": cmd_mute,
    "unmute": cmd_unmute,
    "ban": cmd_ban,
    "unban": cmd_unban,
    "kick": cmd_kick,
    "warn": cmd_warn,
    "unwarn": cmd_unwarn,
    "dm": cmd_dm,
}


@pytest.mark.parametrize("name", COMMANDS)
def test_commands_are_moderator_level_group_only(name: str) -> None:
    spec = get_spec(name)

    assert spec.access is Access.MODERATOR
    assert spec.implemented


@pytest.mark.parametrize("name", COMMANDS)
@pytest.mark.parametrize("access", [Access.ALL, Access.AUDITOR])
async def test_below_moderator_is_denied(
    db: aiosqlite.Connection, name: str, access: Access
) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage(f"/{name} 2h", reply_user=user())

    await run(COMMANDS[name], message, repos, bot, access=access)

    assert message.answers == [ru.ADMIN_ONLY]
    assert bot.calls == []
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_telegram_admin_is_allowed_without_gate(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot(caller_status="administrator")
    message = FakeMessage("/ban", reply_user=user())

    await run(cmd_ban, message, repos, bot, access=None)

    assert len(bot.of("ban_chat_member")) == 1


async def test_plain_member_without_gate_is_denied(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot(caller_status="member")
    message = FakeMessage("/ban", reply_user=user())

    await run(cmd_ban, message, repos, bot, access=None)

    assert message.answers == [ru.ADMIN_ONLY]
    assert bot.calls == []


async def test_private_chat_is_rejected(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage("/mute", chat_type="private", reply_user=user())

    await run(cmd_mute, message, repos, bot, access=MOD)

    assert message.answers == [ru.GROUP_ONLY]
    assert bot.calls == []


# --- цель и срок -------------------------------------------------------------


async def test_mute_by_reply_with_duration_and_reason(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage("/mute 2h флуд", reply_user=user(), reply_id=40)

    before = int(time.time())
    await run(cmd_mute, message, repos, bot, access=MOD)

    [(args, kwargs)] = bot.of("restrict_chat_member")
    assert args == (CHAT_ID, USER)
    assert kwargs["permissions"] == MUTE_PERMISSIONS
    assert before + 7200 <= kwargs["until_date"] <= before + 7200 + 5
    assert len(message.answers) == 1 and "@bob" in message.answers[0]
    [record] = await repos.punishments.list_for_user(CHAT_ID, USER)
    assert (record.kind, record.source, record.moderator_id) == ("mute", "manual", MODERATOR)
    assert record.reason == "флуд"
    event = await repos.events.get(record.event_id)  # type: ignore[arg-type]
    assert event is not None and event.message_id == 40


async def test_mute_without_duration_is_permanent(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()

    await run(cmd_mute, FakeMessage("/mute", reply_user=user()), repos, bot)

    assert bot.of("restrict_chat_member")[0][1]["until_date"] is None


async def test_target_by_username_from_seen_users(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, USER, username="Bob", full_name="Боб")
    bot = FakeBot()
    message = FakeMessage("/ban @bob 1d реклама")

    await run(cmd_ban, message, repos, bot)

    [(args, kwargs)] = bot.of("ban_chat_member")
    assert args == (CHAT_ID, USER)
    assert kwargs["until_date"] is not None


async def test_target_by_numeric_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()

    await run(cmd_ban, FakeMessage("/ban 123456789 1w"), repos, bot)

    assert bot.of("ban_chat_member")[0][0] == (CHAT_ID, 123456789)


async def test_target_by_text_mention(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    mention = SimpleNamespace(
        type="text_mention",
        offset=5,
        length=11,
        user=SimpleNamespace(id=77, username=None, full_name="Вася Пупкин"),
    )
    message = FakeMessage("/ban Вася Пупкин 1d", entities=[mention])

    await run(cmd_ban, message, repos, bot)

    [(args, kwargs)] = bot.of("ban_chat_member")
    assert args == (CHAT_ID, 77)
    assert kwargs["until_date"] is not None
    assert "Вася Пупкин" in message.answers[0]


async def test_unknown_username_suggests_reply_or_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage("/mute @ghost 1h")

    await run(cmd_mute, message, repos, bot)

    assert message.answers == [ru.MANUAL_UNKNOWN_USERNAME.format(username="@ghost")]
    assert bot.calls == []


async def test_missing_target_is_explained(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    message = FakeMessage("/warn")

    await run(cmd_warn, message, repos, FakeBot())

    assert message.answers == [ru.MANUAL_NO_TARGET]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("30", ru.MANUAL_BAD_DURATION.format(value="30")),
        ("0m", ru.MANUAL_DURATION_RANGE),
        ("999d", ru.MANUAL_DURATION_RANGE),
    ],
)
async def test_invalid_duration_is_an_explicit_error(
    db: aiosqlite.Connection, args: str, expected: str
) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage(f"/mute {args}", reply_user=user())

    await run(cmd_mute, message, repos, bot)

    assert message.answers == [expected]
    assert bot.calls == []
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_mention_in_text_is_reason_when_replying(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, 6, username="eve")
    bot = FakeBot()

    await run(cmd_ban, FakeMessage("/ban @eve спам", reply_user=user()), repos, bot)

    assert bot.of("ban_chat_member")[0][0] == (CHAT_ID, USER)
    [record] = await repos.punishments.list_for_user(CHAT_ID, USER)
    assert record.reason == "@eve спам"


async def test_anonymous_admin_is_logged_without_moderator(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    message = FakeMessage("/ban", reply_user=user(), sender_chat_id=CHAT_ID)

    await run(cmd_ban, message, repos, FakeBot(), access=Access.ADMIN)

    [record] = await repos.punishments.list_for_user(CHAT_ID, USER)
    assert record.moderator_id is None


async def test_protected_target_gets_refusal_in_chat(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    bot.statuses[10] = "creator"
    message = FakeMessage("/ban", reply_user=user(10, "owner"))

    await run(cmd_ban, message, repos, bot)

    assert message.answers == [ru.MANUAL_PROTECT_ADMIN]
    assert bot.of("ban_chat_member") == []


# --- остальные команды -------------------------------------------------------


async def test_unmute_and_unban_by_username(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, USER, username="bob")
    bot = FakeBot()

    await run(cmd_unmute, FakeMessage("/unmute @bob"), repos, bot)
    await run(cmd_unban, FakeMessage("/unban 5 ."), repos, bot)  # короткое число — не id

    assert len(bot.of("restrict_chat_member")) == 1
    assert bot.of("restrict_chat_member")[0][0] == (CHAT_ID, USER)
    assert bot.of("unban_chat_member") == []


async def test_unban_by_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()

    await run(cmd_unban, FakeMessage("/unban 123456789"), repos, bot)

    assert bot.of("unban_chat_member") == [((CHAT_ID, 123456789), {"only_if_banned": True})]


async def test_kick_takes_reason_but_no_duration(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()

    await run(cmd_kick, FakeMessage("/kick 2h рекламит", reply_user=user()), repos, bot)

    assert bot.mutating() == ["ban_chat_member", "unban_chat_member"]
    [record] = await repos.punishments.list_for_user(CHAT_ID, USER)
    assert record.reason == "2h рекламит"


async def test_warn_and_unwarn_roundtrip(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    warn = FakeMessage("/warn флуд", reply_user=user())
    unwarn = FakeMessage("/unwarn", reply_user=user())

    await run(cmd_warn, warn, repos, bot)
    assert await repos.warnings.count_active(CHAT_ID, USER) == 1
    await run(cmd_unwarn, unwarn, repos, bot)

    assert await repos.warnings.count_active(CHAT_ID, USER) == 0
    assert unwarn.answers == [ru.MANUAL_UNWARNED.format(who="@bob", count=1)]


async def test_warn_ttl_comes_from_moderation_service(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    moderation = SimpleNamespace(warn_ttl=3600, executor=None)

    await run(
        cmd_warn, FakeMessage("/warn", reply_user=user()), repos, FakeBot(), moderation=moderation
    )

    [warning] = await repos.warnings.list_active(CHAT_ID, USER)
    assert warning.expires_at is not None
    assert warning.expires_at - warning.created_at == 3600


async def test_replies_go_through_executor_when_present(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    executor = FakeExecutor()
    moderation = SimpleNamespace(executor=executor)
    message = FakeMessage("/ban", reply_user=user())

    await run(cmd_ban, message, repos, FakeBot(), moderation=moderation)

    assert message.answers == []
    [action] = executor.actions
    assert action.kind is ActionKind.NOTIFY_ADMINS
    assert action.chat_id == CHAT_ID
    assert "@bob" in action.text


# --- dm ----------------------------------------------------------------------


async def test_dm_deletes_replied_message_and_command(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage("/dm", reply_user=user(), reply_id=40)

    await run(cmd_dm, message, repos, bot)

    assert bot.of("delete_message") == [((CHAT_ID, 40), {}), ((CHAT_ID, 100), {})]
    assert message.answers == []


async def test_dm_needs_reply(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage("/dm")

    await run(cmd_dm, message, repos, bot)

    assert message.answers == [ru.MANUAL_DM_NEEDS_REPLY]
    assert bot.calls == []


async def test_dm_reports_telegram_refusal(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    error = "Bad Request: message can't be deleted"
    bot.delete_errors = [
        TelegramBadRequest(method=None, message=error)  # type: ignore[arg-type]
    ]
    message = FakeMessage("/dm", reply_user=user())

    await run(cmd_dm, message, repos, bot)

    assert message.answers == [ru.MANUAL_TG_ERROR.format(error=escape(error))]
    assert len(bot.of("delete_message")) == 1


@pytest.mark.parametrize("access", [Access.ALL, Access.AUDITOR])
async def test_dm_denied_below_moderator(db: aiosqlite.Connection, access: Access) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot()
    message = FakeMessage("/dm", reply_user=user())

    await run(cmd_dm, message, repos, bot, access=access)

    assert message.answers == [ru.ADMIN_ONLY]
    assert bot.calls == []
