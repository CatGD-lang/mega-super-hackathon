"""Кеш аватаров обновляет бот, без запросов к Telegram из веб-процесса."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChat

from app.services import portal, profile_avatar

OWNER = 101
PHOTO = b"\xff\xd8\xffjpeg\xff\xd9"


@pytest.fixture
async def account(db):
    await portal.register_account(db, OWNER, "owner@example.test", "secret123")
    await portal.touch_profile(db, OWNER, first_name="Ирина")
    return OWNER


def fake_bot(*, chat_id=OWNER, kind="private", file_id="small-photo", content=PHOTO):
    async def download(_, *, destination):
        destination.write(content)

    return SimpleNamespace(
        get_chat=AsyncMock(return_value=SimpleNamespace(
            id=chat_id, type=kind,
            photo=SimpleNamespace(small_file_id=file_id) if file_id else None,
        )),
        download=AsyncMock(side_effect=download),
    )


async def test_refresh_gets_small_photo_for_known_accounts_only(db, account):
    await portal.register_account(db, 202, "unknown@example.test", "secret123")
    await portal.touch_profile(db, 303, first_name="Без аккаунта")
    bot = fake_bot()

    await profile_avatar.refresh_avatars(bot, db)
    await profile_avatar.refresh_avatars(bot, db)

    bot.get_chat.assert_awaited_once_with(account)
    assert bot.download.await_args.args == ("small-photo",)
    assert await profile_avatar.cached_avatar(db, account) == PHOTO
    assert await profile_avatar.cached_avatar(db, account, metadata_only=True) is True
    assert await profile_avatar.cached_avatar(db, 202) is None


@pytest.mark.parametrize("result", ["removed", "unavailable", "other-user", "too-big", "bad-type"])
async def test_refresh_clears_previous_photo_when_not_available(db, account, result):
    await profile_avatar.refresh_avatars(fake_bot(), db)
    async with db.execute(
        "UPDATE portal_avatars SET checked_at = checked_at - ? WHERE telegram_id = ?",
        (profile_avatar.REFRESH_SECONDS, account),
    ):
        pass
    await db.commit()

    bot = {
        "removed": fake_bot(file_id=None),
        "unavailable": fake_bot(),
        "other-user": fake_bot(chat_id=202),
        "too-big": fake_bot(content=b"x" * (profile_avatar.MAX_AVATAR_BYTES + 1)),
        "bad-type": fake_bot(content=b"<svg></svg>"),
    }[result]
    if result == "unavailable":
        bot.get_chat.side_effect = TelegramBadRequest(
            method=GetChat(chat_id=account), message="chat not found",
        )
    await profile_avatar.refresh_avatars(bot, db)

    if result in {"removed", "unavailable", "other-user"}:
        bot.download.assert_not_awaited()
    assert await profile_avatar.cached_avatar(db, account) is None
