"""Закрепы и настройки варнов: /pin /npin /unpin /unpinall /warnlimit /warnaction."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject

from app.commands import Access, get_spec
from app.db.repositories import Repositories
from app.handlers.commands import cmd_settings
from app.handlers.pins import (
    cmd_npin,
    cmd_pin,
    cmd_unpin,
    cmd_unpinall,
    cmd_warnaction,
    cmd_warnlimit,
)
from app.services.warn_settings import describe_chat_limit
from app.texts import ru

CHAT_ID = -1001
BOT_ID = 999
HOUR = 3600
DAY = 86400
MOD = Access.MODERATOR
ADM = Access.ADMIN


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=None, message=text)  # type: ignore[arg-type]


class FakeMessage:
    def __init__(
        self,
        chat_type: str = "supergroup",
        *,
        reply_id: int | None = None,
        topic_service: bool = False,
    ) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Чат")
        self.from_user = SimpleNamespace(id=1)
        self.sender_chat = None
        self.reply_to_message = (
            SimpleNamespace(
                message_id=reply_id,
                forum_topic_created=object() if topic_service else None,
            )
            if reply_id is not None
            else None
        )
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


class FakeBot:
    def __init__(
        self,
        *,
        bot_status: str = "administrator",
        can_pin: bool = True,
        caller_status: str = "administrator",
    ) -> None:
        self.id = BOT_ID
        self.bot_status = bot_status
        self.can_pin = can_pin
        self.caller_status = caller_status
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.errors: dict[str, Exception] = {}

    def of(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(a, k) for method, a, k in self.calls if method == name]

    def _maybe_raise(self, name: str) -> None:
        if name in self.errors:
            raise self.errors[name]

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        if user_id == BOT_ID:
            self._maybe_raise("bot_member")
            return SimpleNamespace(status=self.bot_status, can_pin_messages=self.can_pin)
        return SimpleNamespace(status=self.caller_status)

    async def pin_chat_message(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("pin_chat_message", args, kwargs))
        self._maybe_raise("pin_chat_message")
        return True

    async def unpin_chat_message(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("unpin_chat_message", args, kwargs))
        self._maybe_raise("unpin_chat_message")
        return True

    async def unpin_all_chat_messages(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("unpin_all_chat_messages", args, kwargs))
        self._maybe_raise("unpin_all_chat_messages")
        return True


# --- pin / npin --------------------------------------------------------------


async def test_pin_is_silent() -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=40)

    await cmd_pin(message, bot, MOD)  # type: ignore[arg-type]

    assert bot.of("pin_chat_message") == [((CHAT_ID, 40), {"disable_notification": True})]
    assert message.answers == [ru.PIN_DONE]


async def test_npin_notifies_participants() -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=40)

    await cmd_npin(message, bot, MOD)  # type: ignore[arg-type]

    assert bot.of("pin_chat_message") == [((CHAT_ID, 40), {"disable_notification": False})]
    assert message.answers == [ru.NPIN_DONE]


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin])
async def test_pin_needs_reply(handler: Any) -> None:
    bot, message = FakeBot(), FakeMessage()

    await handler(message, bot, MOD)

    assert message.answers == [ru.PIN_NEED_REPLY]
    assert bot.calls == []


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin])
async def test_forum_topic_service_message_is_not_a_reply(handler: Any) -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=1, topic_service=True)

    await handler(message, bot, MOD)

    assert message.answers == [ru.PIN_NEED_REPLY]
    assert bot.of("pin_chat_message") == []


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin, cmd_unpin, cmd_unpinall])
@pytest.mark.parametrize("access", [Access.ALL, Access.AUDITOR])
async def test_pins_denied_below_moderator(handler: Any, access: Access) -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=40)

    await handler(message, bot, access)

    assert message.answers == [ru.ADMIN_ONLY]
    assert bot.calls == []


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin, cmd_unpin, cmd_unpinall])
async def test_pins_allowed_for_moderator_and_telegram_admin(handler: Any) -> None:
    for access in (MOD, ADM, None):
        bot, message = FakeBot(), FakeMessage(reply_id=40)
        await handler(message, bot, access)
        assert len(bot.calls) == 1, access


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin, cmd_unpin, cmd_unpinall])
async def test_pins_are_group_only(handler: Any) -> None:
    bot, message = FakeBot(), FakeMessage("private", reply_id=40)

    await handler(message, bot, MOD)

    assert message.answers == [ru.GROUP_ONLY]
    assert bot.calls == []


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin, cmd_unpin, cmd_unpinall])
async def test_bot_not_admin_gets_clear_hint(handler: Any) -> None:
    bot, message = FakeBot(bot_status="member"), FakeMessage(reply_id=40)

    await handler(message, bot, MOD)

    assert message.answers == [ru.PIN_BOT_NOT_ADMIN]
    assert bot.calls == []


@pytest.mark.parametrize("handler", [cmd_pin, cmd_npin, cmd_unpin, cmd_unpinall])
async def test_bot_without_pin_right_gets_clear_hint(handler: Any) -> None:
    bot, message = FakeBot(can_pin=False), FakeMessage(reply_id=40)

    await handler(message, bot, MOD)

    assert message.answers == [ru.PIN_BOT_NO_RIGHT]
    assert bot.calls == []


async def test_bot_owner_does_not_need_explicit_pin_right() -> None:
    bot, message = FakeBot(bot_status="creator", can_pin=False), FakeMessage(reply_id=40)

    await cmd_pin(message, bot, MOD)  # type: ignore[arg-type]

    assert len(bot.of("pin_chat_message")) == 1


async def test_failure_to_read_bot_membership_is_reported() -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=40)
    bot.errors["bot_member"] = bad_request("Bad Request: chat not found")

    await cmd_pin(message, bot, MOD)  # type: ignore[arg-type]

    assert message.answers == [ru.PIN_FAILED.format(error="Bad Request: chat not found")]
    assert bot.calls == []


@pytest.mark.parametrize(
    ("handler", "method"),
    [
        (cmd_pin, "pin_chat_message"),
        (cmd_npin, "pin_chat_message"),
        (cmd_unpin, "unpin_chat_message"),
        (cmd_unpinall, "unpin_all_chat_messages"),
    ],
)
async def test_telegram_error_is_shown_escaped(handler: Any, method: str) -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=40)
    bot.errors[method] = bad_request("Bad Request: <message> not found")

    await handler(message, bot, MOD)

    assert message.answers == [ru.PIN_FAILED.format(error="Bad Request: &lt;message&gt; not found")]


# --- unpin / unpinall --------------------------------------------------------


async def test_unpin_with_reply_unpins_that_message() -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=40)

    await cmd_unpin(message, bot, MOD)  # type: ignore[arg-type]

    assert bot.of("unpin_chat_message") == [((CHAT_ID,), {"message_id": 40})]
    assert message.answers == [ru.UNPIN_DONE]


async def test_unpin_without_reply_unpins_latest() -> None:
    bot, message = FakeBot(), FakeMessage()

    await cmd_unpin(message, bot, MOD)  # type: ignore[arg-type]

    assert bot.of("unpin_chat_message") == [((CHAT_ID,), {})]
    assert message.answers == [ru.UNPIN_LAST_DONE]


async def test_unpin_ignores_forum_topic_service_reply() -> None:
    bot, message = FakeBot(), FakeMessage(reply_id=1, topic_service=True)

    await cmd_unpin(message, bot, MOD)  # type: ignore[arg-type]

    assert bot.of("unpin_chat_message") == [((CHAT_ID,), {})]
    assert message.answers == [ru.UNPIN_LAST_DONE]


async def test_unpinall() -> None:
    bot, message = FakeBot(), FakeMessage()

    await cmd_unpinall(message, bot, MOD)  # type: ignore[arg-type]

    assert bot.of("unpin_all_chat_messages") == [((CHAT_ID,), {})]
    assert message.answers == [ru.UNPINALL_DONE]


# --- /warnlimit --------------------------------------------------------------


def test_warn_settings_commands_are_admin_only() -> None:
    assert get_spec("warnlimit").access is Access.ADMIN
    assert get_spec("warnaction").access is Access.ADMIN
    for name in ("pin", "npin", "unpin", "unpinall"):
        assert get_spec(name).access is Access.MODERATOR


async def warnlimit(
    repos: Repositories, args: str | None, access: Access | None = ADM
) -> list[str]:
    message = FakeMessage()
    await cmd_warnlimit(message, CommandObject(args=args), FakeBot(), repos, access)  # type: ignore[arg-type]
    return message.answers


async def warnaction(
    repos: Repositories, args: str | None, access: Access | None = ADM
) -> list[str]:
    message = FakeMessage()
    await cmd_warnaction(message, CommandObject(args=args), FakeBot(), repos, access)  # type: ignore[arg-type]
    return message.answers


async def test_warnlimit_without_args_shows_current(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    answers = await warnlimit(repos, None)

    assert answers == [ru.WARNLIMIT_CURRENT.format(limit=3, action=ru.LIMIT_ACTION_DEFAULT)]


@pytest.mark.parametrize("value", [1, 7, 20])
async def test_warnlimit_sets_value(db: aiosqlite.Connection, value: int) -> None:
    repos = Repositories.from_connection(db)

    answers = await warnlimit(repos, str(value))

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.max_warnings == value
    assert answers == [ru.WARNLIMIT_SET.format(limit=value, action=ru.LIMIT_ACTION_DEFAULT)]


@pytest.mark.parametrize("value", ["0", "21", "-3", "abc", "2.5", "3 4"])
async def test_warnlimit_rejects_bad_values(db: aiosqlite.Connection, value: str) -> None:
    repos = Repositories.from_connection(db)

    answers = await warnlimit(repos, value)

    assert answers == [ru.WARNLIMIT_INVALID]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.max_warnings == 3


@pytest.mark.parametrize("access", [Access.ALL, Access.AUDITOR, Access.MODERATOR])
async def test_warn_settings_denied_below_admin(db: aiosqlite.Connection, access: Access) -> None:
    repos = Repositories.from_connection(db)

    assert await warnlimit(repos, "5", access) == [ru.ADMIN_ONLY]
    assert await warnaction(repos, "ban", access) == [ru.ADMIN_ONLY]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is None  # даже чат не создан: отказ раньше любой записи


async def test_warn_settings_allowed_for_telegram_admin_without_gate(
    db: aiosqlite.Connection,
) -> None:
    repos = Repositories.from_connection(db)

    assert "5" in (await warnlimit(repos, "5", None))[0]


# --- /warnaction -------------------------------------------------------------


async def test_warnaction_without_args_shows_default(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    answers = await warnaction(repos, None)

    assert answers == [ru.WARNACTION_CURRENT.format(action=ru.LIMIT_ACTION_DEFAULT)]


@pytest.mark.parametrize(
    ("args", "action", "duration", "shown"),
    [
        ("mute", "mute", 0, ru.LIMIT_ACTION_MUTE.format(duration="1 ч")),
        ("mute 2h", "mute", 2 * HOUR, ru.LIMIT_ACTION_MUTE.format(duration="2 ч")),
        ("mute 1д 3ч", "mute", DAY + 3 * HOUR, ru.LIMIT_ACTION_MUTE.format(duration="1 д 3 ч")),
        ("kick", "kick", 0, ru.LIMIT_ACTION_KICK),
        ("ban", "ban", 0, ru.LIMIT_ACTION_BAN.format(duration="навсегда")),
        ("ban 7d", "ban", 7 * DAY, ru.LIMIT_ACTION_BAN.format(duration="7 д")),
    ],
)
async def test_warnaction_sets_action_and_duration(
    db: aiosqlite.Connection, args: str, action: str, duration: int, shown: str
) -> None:
    repos = Repositories.from_connection(db)

    answers = await warnaction(repos, args)

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.limit_action, chat.limit_duration) == (action, duration)
    assert answers == [ru.WARNACTION_SET.format(action=shown)]


async def test_warnaction_default_restores_old_behaviour(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await warnaction(repos, "ban 7d")

    answers = await warnaction(repos, "default")

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.limit_action, chat.limit_duration) == (None, 0)
    assert answers == [ru.WARNACTION_SET.format(action=ru.LIMIT_ACTION_DEFAULT)]


async def test_warnaction_shows_current_after_change(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await warnaction(repos, "kick")

    assert await warnaction(repos, None) == [
        ru.WARNACTION_CURRENT.format(action=ru.LIMIT_ACTION_KICK)
    ]
    assert await warnlimit(repos, None) == [
        ru.WARNLIMIT_CURRENT.format(limit=3, action=ru.LIMIT_ACTION_KICK)
    ]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("warn", ru.WARNACTION_USAGE),
        ("explode", ru.WARNACTION_USAGE),
        ("default 2h", ru.WARNACTION_USAGE),
        ("kick 1h", ru.WARNACTION_KICK_NO_DURATION),
        ("mute 5", ru.WARNACTION_BAD_DURATION),
        ("mute 30s", ru.WARNACTION_BAD_DURATION),
        ("ban 400d", ru.WARNACTION_BAD_DURATION),
        ("ban 0m", ru.WARNACTION_BAD_DURATION),
    ],
)
async def test_warnaction_bad_input_changes_nothing(
    db: aiosqlite.Connection, args: str, expected: str
) -> None:
    repos = Repositories.from_connection(db)
    await warnaction(repos, "ban 1d")

    answers = await warnaction(repos, args)

    assert answers == [expected]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.limit_action, chat.limit_duration) == ("ban", DAY)


async def test_warnaction_does_not_touch_warnlimit(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await warnlimit(repos, "6")

    await warnaction(repos, "mute 1h")
    await warnlimit(repos, "7")

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.max_warnings, chat.limit_action, chat.limit_duration) == (7, "mute", HOUR)


async def test_settings_shows_limit_and_action(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await warnlimit(repos, "4")
    await warnaction(repos, "ban 7d")
    message = FakeMessage()

    await cmd_settings(message, FakeBot(), repos, ADM)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    text = message.answers[-1]
    assert "Предупреждений до наказания: 4" in text
    assert describe_chat_limit(chat) in text
    assert ru.LIMIT_ACTION_BAN.format(duration="7 д") in text
