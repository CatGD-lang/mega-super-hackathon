"""Проверка прав бота в чатах при старте."""

from __future__ import annotations

from types import SimpleNamespace

from aiogram.exceptions import TelegramAPIError

from app.utils.rights import check_chat_rights, check_startup_rights

CHAT_ID = -1001
BOT_ID = 999


class FakeBot:
    def __init__(self, member: object | Exception) -> None:
        self.id = BOT_ID
        self.member = member

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        if isinstance(self.member, Exception):
            raise self.member
        return self.member


class FakeChats:
    def __init__(self, chat_ids: list[int]) -> None:
        self.chat_ids = chat_ids

    async def list_enabled(self) -> list[object]:
        return [SimpleNamespace(chat_id=chat_id) for chat_id in self.chat_ids]


class FakeRepos:
    def __init__(self, chat_ids: list[int]) -> None:
        self.chats = FakeChats(chat_ids)


async def test_admin_with_rights_is_ok() -> None:
    bot = FakeBot(
        SimpleNamespace(
            status="administrator",
            can_delete_messages=True,
            can_restrict_members=True,
        )
    )

    rights = await check_chat_rights(bot, CHAT_ID)  # type: ignore[arg-type]

    assert rights is not None
    assert rights.ok is True


async def test_admin_without_restrict_is_a_problem() -> None:
    bot = FakeBot(
        SimpleNamespace(
            status="administrator",
            can_delete_messages=True,
            can_restrict_members=False,
        )
    )

    rights = await check_chat_rights(bot, CHAT_ID)  # type: ignore[arg-type]

    assert rights is not None
    assert rights.ok is False
    assert rights.can_restrict is False


async def test_member_is_not_admin() -> None:
    bot = FakeBot(SimpleNamespace(status="member"))

    rights = await check_chat_rights(bot, CHAT_ID)  # type: ignore[arg-type]

    assert rights is not None
    assert rights.ok is False


async def test_creator_has_all_rights() -> None:
    bot = FakeBot(SimpleNamespace(status="creator"))

    rights = await check_chat_rights(bot, CHAT_ID)  # type: ignore[arg-type]

    assert rights is not None
    assert rights.ok is True


async def test_api_error_returns_none() -> None:
    bot = FakeBot(TelegramAPIError(method=SimpleNamespace(), message="bot was kicked"))

    assert await check_chat_rights(bot, CHAT_ID) is None  # type: ignore[arg-type]


async def test_startup_reports_only_problem_chats() -> None:
    bot = FakeBot(
        SimpleNamespace(
            status="administrator",
            can_delete_messages=True,
            can_restrict_members=True,
        )
    )
    repos = FakeRepos([-1001])

    assert await check_startup_rights(bot, repos) == []  # type: ignore[arg-type]


async def test_startup_marks_unreachable_chat() -> None:
    bot = FakeBot(TelegramAPIError(method=SimpleNamespace(), message="forbidden"))
    repos = FakeRepos([-1001])

    problems = await check_startup_rights(bot, repos)  # type: ignore[arg-type]

    assert len(problems) == 1
    assert problems[0].status == "unknown"
    assert problems[0].ok is False
