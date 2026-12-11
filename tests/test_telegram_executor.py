"""Telegram-исполнитель: вызовы Bot API без сети."""

from __future__ import annotations

from types import SimpleNamespace

from app.services.actions import ActionKind, ModerationAction
from app.services.telegram_executor import TelegramActionExecutor

CHAT_ID = -1001
USER_ID = 7
MESSAGE_ID = 42


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.calls.append(("delete", chat_id, message_id))

    async def restrict_chat_member(self, chat_id: int, user_id: int, **kwargs: object) -> None:
        self.calls.append(("restrict", chat_id, user_id, kwargs))

    async def ban_chat_member(self, chat_id: int, user_id: int, **kwargs: object) -> None:
        self.calls.append(("ban", chat_id, user_id, kwargs))

    async def unban_chat_member(self, chat_id: int, user_id: int, **kwargs: object) -> None:
        self.calls.append(("unban", chat_id, user_id, kwargs))

    async def send_message(self, chat_id: int, text: str, **kwargs: object) -> object:
        self.calls.append(("send", chat_id, text, kwargs))
        return SimpleNamespace(message_id=555)


def make_action(kind: ActionKind, **overrides: object) -> ModerationAction:
    values: dict[str, object] = {
        "kind": kind,
        "chat_id": CHAT_ID,
        "user_id": USER_ID,
        "message_id": MESSAGE_ID,
        "text": "текст",
    }
    values.update(overrides)
    return ModerationAction(**values)  # type: ignore[arg-type]


def make_executor(**kwargs: object) -> tuple[TelegramActionExecutor, FakeBot]:
    bot = FakeBot()
    return TelegramActionExecutor(bot, notice_ttl=0, **kwargs), bot  # type: ignore[arg-type]


async def test_delete_calls_bot() -> None:
    executor, bot = make_executor()
    await executor.execute(make_action(ActionKind.DELETE))
    assert bot.calls == [("delete", CHAT_ID, MESSAGE_ID)]


async def test_warn_has_no_bot_call() -> None:
    executor, bot = make_executor()
    await executor.execute(make_action(ActionKind.WARN))
    assert bot.calls == []


async def test_mute_restricts_until_deadline() -> None:
    executor, bot = make_executor(clock=lambda: 1000.0)
    await executor.execute(make_action(ActionKind.MUTE, duration=3600))

    assert len(bot.calls) == 1
    _, chat_id, user_id, kwargs = bot.calls[0]
    assert (chat_id, user_id) == (CHAT_ID, USER_ID)
    assert kwargs["until_date"] == 4600
    assert kwargs["permissions"].can_send_messages is False


async def test_permanent_ban_has_no_deadline() -> None:
    executor, bot = make_executor(clock=lambda: 1000.0)
    await executor.execute(make_action(ActionKind.BAN, duration=0))

    _, _, _, kwargs = bot.calls[0]
    assert kwargs["until_date"] is None


async def test_kick_bans_then_unbans() -> None:
    executor, bot = make_executor()
    await executor.execute(make_action(ActionKind.KICK))

    assert [call[0] for call in bot.calls] == ["ban", "unban"]


async def test_notify_goes_to_log_channel() -> None:
    executor, bot = make_executor()
    await executor.execute(
        make_action(ActionKind.NOTIFY_ADMINS, log_channel_id=-1009, text="алерт")
    )

    assert bot.calls == [
        ("send", -1009, "алерт", {"disable_notification": True}),
    ]


async def test_notice_auto_delete_is_disabled_by_zero_ttl() -> None:
    executor, bot = make_executor()
    await executor.execute(make_action(ActionKind.NOTIFY_ADMINS))

    assert bot.calls[0][0] == "send"
    assert len(executor._tasks) == 0


async def test_help_replies_to_source_message() -> None:
    executor, bot = make_executor()
    await executor.execute(make_action(ActionKind.SEND_HELP, text="помощь"))

    _, chat_id, text, kwargs = bot.calls[0]
    assert (chat_id, text) == (CHAT_ID, "помощь")
    # Актуальный способ: ReplyParameters вместо deprecated reply_to_message_id.
    reply = kwargs["reply_parameters"]
    assert reply.message_id == MESSAGE_ID
    assert reply.allow_sending_without_reply is True
    assert "reply_to_message_id" not in kwargs
    assert "allow_sending_without_reply" not in kwargs


async def test_missing_user_is_ignored() -> None:
    executor, bot = make_executor()
    await executor.execute(make_action(ActionKind.MUTE, user_id=None))

    assert bot.calls == []
