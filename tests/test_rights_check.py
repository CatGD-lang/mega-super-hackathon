"""Проверка прав и privacy mode по ALLOWED_CHAT_IDS: офлайн, на моках Bot."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramAPIError

from app.utils.rights import (
    check_allowed_chats_rights,
    check_privacy_mode,
    run_startup_rights_check,
)

FULL = SimpleNamespace(
    status="administrator",
    can_delete_messages=True,
    can_restrict_members=True,
    can_manage_chat=True,
)


class FakeBot:
    def __init__(
        self,
        members: dict[int, object | Exception],
        me: object | Exception | None = None,
    ) -> None:
        self.id = 999
        self.members = members
        self.me = me if me is not None else SimpleNamespace(can_read_all_group_messages=False)
        self.calls: list[int] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        self.calls.append(chat_id)
        result = self.members[chat_id]
        if isinstance(result, Exception):
            raise result
        return result

    async def get_me(self) -> object:
        if isinstance(self.me, Exception):
            raise self.me
        return self.me


async def test_all_rights_present_no_problems() -> None:
    bot = FakeBot({-1: FULL})

    assert await check_allowed_chats_rights(bot, [-1]) == []  # type: ignore[arg-type]


async def test_missing_rights_are_listed(caplog: pytest.LogCaptureFixture) -> None:
    member = SimpleNamespace(
        status="administrator",
        can_delete_messages=False,
        can_restrict_members=True,
        can_manage_chat=False,
    )
    bot = FakeBot({-1: member})

    with caplog.at_level(logging.WARNING):
        problems = await check_allowed_chats_rights(bot, [-1])  # type: ignore[arg-type]

    assert [p.missing for p in problems] == [["delete_messages", "can_manage_chat"]]
    assert "delete_messages" in caplog.text


async def test_plain_member_reported() -> None:
    bot = FakeBot({-1: SimpleNamespace(status="member")})

    problems = await check_allowed_chats_rights(bot, [-1])  # type: ignore[arg-type]

    assert len(problems) == 1
    assert len(problems[0].missing) == 3


async def test_creator_has_everything() -> None:
    bot = FakeBot({-1: SimpleNamespace(status="creator")})

    assert await check_allowed_chats_rights(bot, [-1]) == []  # type: ignore[arg-type]


async def test_error_in_one_chat_does_not_stop_others() -> None:
    kicked = TelegramAPIError(method=SimpleNamespace(), message="kicked")
    bot = FakeBot({-1: kicked, -2: SimpleNamespace(status="member")})

    problems = await check_allowed_chats_rights(bot, [-1, -2])  # type: ignore[arg-type]

    assert bot.calls == [-1, -2]
    assert [p.chat_id for p in problems] == [-1, -2]
    assert problems[0].status == "unknown"


async def test_privacy_mode_warning(caplog: pytest.LogCaptureFixture) -> None:
    bot = FakeBot({})

    with caplog.at_level(logging.WARNING):
        assert await check_privacy_mode(bot) is True  # type: ignore[arg-type]

    assert "privacy mode" in caplog.text


async def test_privacy_mode_disabled_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    bot = FakeBot({}, me=SimpleNamespace(can_read_all_group_messages=True))

    with caplog.at_level(logging.WARNING):
        assert await check_privacy_mode(bot) is False  # type: ignore[arg-type]

    assert "privacy" not in caplog.text


async def test_privacy_mode_api_error_returns_none() -> None:
    bot = FakeBot({}, me=TelegramAPIError(method=SimpleNamespace(), message="net"))

    assert await check_privacy_mode(bot) is None  # type: ignore[arg-type]


async def test_startup_check_never_raises() -> None:
    bot = FakeBot({-1: RuntimeError("boom")}, me=RuntimeError("boom"))

    assert await run_startup_rights_check(bot, [-1]) == []  # type: ignore[arg-type]


async def test_startup_check_without_chats_skips_get_chat_member() -> None:
    bot = FakeBot({})

    assert await run_startup_rights_check(bot, ()) == []  # type: ignore[arg-type]
    assert bot.calls == []
