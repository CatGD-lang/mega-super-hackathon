"""Команда status: дата входа, активные варны, действующие наказания, права."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree

import aiosqlite
import pytest
from aiogram.filters import CommandObject

from app.commands import Access, get_spec
from app.db.repositories import Repositories
from app.handlers.status import cmd_status, format_date
from app.texts import ru
from app.texts import status as texts

CHAT_ID = -1001
OTHER_CHAT = -1002
ADMIN = 1
USER = 5
JOINED = 1_700_000_000


class FakeMessage:
    def __init__(
        self, text: str, *, reply_user: SimpleNamespace | None = None, chat_type: str = "supergroup"
    ) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Чат")
        self.from_user = SimpleNamespace(id=ADMIN)
        self.sender_chat = None
        self.text = text
        self.entities = None
        self.message_id = 100
        self.reply_to_message = (
            SimpleNamespace(from_user=reply_user, message_id=40, forum_topic_created=None)
            if reply_user is not None
            else None
        )
        self.answers: list[str] = []

    @property
    def args(self) -> str | None:
        parts = self.text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else None

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


class FakeBot:
    id = 999

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        return SimpleNamespace(status="administrator" if user_id == ADMIN else "member")

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("status ничего не меняет в Telegram")


def user(user_id: int = USER) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username="bob", full_name="Боб", is_bot=False)


async def run(
    message: FakeMessage, db: aiosqlite.Connection, *, access: Access | None = Access.AUDITOR
) -> list[str]:
    repos = Repositories.from_connection(db)
    await cmd_status(message, CommandObject(args=message.args), FakeBot(), repos, None, access)  # type: ignore[arg-type]
    return message.answers


def test_status_is_registered_for_auditors() -> None:
    spec = get_spec("status")

    assert spec.implemented
    assert spec.access is Access.AUDITOR


async def test_status_by_reply_shows_join_warns_and_punishments(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, USER, username="bob", joined=True, now=JOINED)
    await repos.warnings.add(CHAT_ID, USER)
    await repos.warnings.add(CHAT_ID, USER)
    await repos.punishments.add(CHAT_ID, USER, "mute", source="manual", until=4_000_000_000)
    await repos.punishments.add(CHAT_ID, USER, "ban", source="auto")
    await repos.punishments.add(CHAT_ID, USER, "mute", source="manual", until=10)  # истёк

    [text] = await run(FakeMessage("/status", reply_user=user()), db)

    assert "@bob" in text and f"<code>{USER}</code>" in text
    assert format_date(JOINED) in text
    assert "Действующие предупреждения: 2" in text
    assert f"запрет писать (до {format_date(4_000_000_000)})" in text
    assert f"блокировка ({texts.STATUS_FOREVER})" in text
    assert text.count("запрет писать") == 1


async def test_status_by_username_and_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, USER, username="Bob", full_name="Боб", now=JOINED)

    [by_nick] = await run(FakeMessage("/status @bob"), db)
    [by_id] = await run(FakeMessage("/status 123456789"), db)

    assert f"Дата вступления или первого появления: {format_date(JOINED)}" in by_nick
    assert "Действующие предупреждения: 0" in by_nick
    assert f"Действующие ограничения: {texts.STATUS_NO_PUNISHMENTS}" in by_nick
    assert "123456789" in by_id and texts.STATUS_UNKNOWN_DATE in by_id


async def test_status_splits_long_punishment_list(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    untils = [4_000_000_000 + i * 60 for i in range(200)]
    for until in untils:
        await repos.punishments.add(CHAT_ID, USER, "mute", source="manual", until=until, now=JOINED)
    target = user()
    target.username = None
    target.full_name = "Боб <&> " + "😀" * 32

    answers = await run(FakeMessage("/status", reply_user=target), db)

    assert len(answers) > 2
    entries = []
    for answer in answers:
        plain = "".join(ElementTree.fromstring(f"<card>{answer}</card>").itertext())
        assert len(plain.encode("utf-16-le")) // 2 <= 4096
        assert target.full_name in plain
        entries.extend(plain.partition("Действующие ограничения: ")[2].split(", "))
    assert entries == [f"запрет писать (до {format_date(until)})" for until in reversed(untils)]


async def test_status_data_is_per_chat(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.warnings.add(OTHER_CHAT, USER)
    await repos.punishments.add(OTHER_CHAT, USER, "ban", source="manual")

    [text] = await run(FakeMessage("/status", reply_user=user()), db)

    assert "Действующие предупреждения: 0" in text
    assert f"Действующие ограничения: {texts.STATUS_NO_PUNISHMENTS}" in text


async def test_status_bad_target(db: aiosqlite.Connection) -> None:
    assert await run(FakeMessage("/status"), db) == [ru.MANUAL_NO_TARGET]
    [unknown] = await run(FakeMessage("/status @nobody"), db)
    assert "nobody" in unknown


@pytest.mark.parametrize("access", [Access.ALL])
async def test_plain_member_is_denied(db: aiosqlite.Connection, access: Access) -> None:
    answers = await run(FakeMessage("/status", reply_user=user()), db, access=access)

    assert answers == [ru.ADMIN_ONLY]


async def test_private_chat_rejected(db: aiosqlite.Connection) -> None:
    answers = await run(FakeMessage("/status", reply_user=user(), chat_type="private"), db)

    assert answers == [ru.GROUP_ONLY]
