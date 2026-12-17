from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import CommandObject
from aiogram.types import User

from app.commands import Access
from app.db.repositories import Repositories
from app.handlers.rating import cmd_rating, cmd_rating_settings
from app.services.rating import (
    FREQUENCY_WINDOW,
    Rating,
    RatingService,
    RatingSettings,
    Sanction,
    on_join,
    score,
)


def test_score_weights_recent_frequency_and_caps_total():
    assert score([Sanction("kick", 0, None, None)]) == 3
    assert score([Sanction("mute", 0, 100, None)]) == 10
    assert score([Sanction("ban", 0, None, None)]) == 24
    assert score([Sanction("warn", 0, None, None), Sanction("ban", 1, None, None)]) == 33
    assert score([
        Sanction("warn", 0, None, None), Sanction("ban", FREQUENCY_WINDOW, None, None)
    ]) == 27
    assert score(Sanction("ban", i, None, None) for i in range(12)) == 100


@pytest.mark.parametrize(("kind", "until", "revoked", "expected"), [
    ("warn", 200, 125, 1.5),  # TTL счётчика не делает варн срочным наказанием
    ("kick", None, 130, 1.5),
    ("ban", None, 130, 12),
    ("mute", 200, 125, 2.5),
    ("mute", 200, 100, 0),
    ("mute", 200, 220, 10),
    ("mute", 200, None, 10),
])
def test_revocation_removes_points_proportionally(kind, until, revoked, expected):
    assert score([Sanction(kind, 100, until, revoked)]) == expected


async def test_local_and_overall_use_separate_frequency_and_history(db):
    repos = Repositories.from_connection(db)
    await repos.punishments.add(-10, 7, "warn", source="manual", now=100)
    mute = await repos.punishments.add(-20, 7, "mute", source="auto", now=110, until=210)
    await repos.punishments.add(-20, 9, "ban", source="auto", now=111)
    rating = RatingService(db)
    assert await rating.get(-10, 7) == Rating(3, 15.5)
    assert await rating.get(-20, 7) == Rating(10, 15.5)
    assert await rating.get(-30, 7) == Rating(0, 15.5)
    await repos.punishments.revoke(mute, now=160)
    assert await rating.get(-20, 7) == Rating(5, 9.25)


def group_message(**kwargs):
    return SimpleNamespace(
        chat=SimpleNamespace(id=-10, type="supergroup"), answer=AsyncMock(), **kwargs
    )


async def test_lookup_targets_and_admin_settings(db):
    repos = Repositories.from_connection(db)
    bot = SimpleNamespace()
    message = group_message()
    service = RatingService(db)
    await repos.seen_users.touch(-10, 7, username="Alice")
    await repos.punishments.add(-10, 7, "warn", source="manual", now=100)
    assert await service.settings(-10) == RatingSettings()

    for arg in ("@ALICE", "7"):
        await cmd_rating(message, CommandObject(args=arg), bot, repos, db, Access.ALL)
        assert "3/100" in message.answer.call_args.args[0]
    disable_lookup = CommandObject(args="lookup off")
    await cmd_rating_settings(message, disable_lookup, bot, repos, db, Access.MODERATOR)
    assert (await service.settings(-10)).lookup
    await cmd_rating_settings(message, disable_lookup, bot, repos, db, Access.ADMIN)
    await cmd_rating_settings(message, CommandObject(args="join on"), bot, repos, db, Access.ADMIN)
    await cmd_rating(message, CommandObject(args="7"), bot, repos, db, Access.ALL)
    assert "отключили просмотр рейтинга" in message.answer.call_args.args[0]
    assert await service.settings(-10) == RatingSettings(lookup=False, join=True)
    assert await service.settings(-20) == RatingSettings()


async def test_join_default_off_then_only_first_join_even_with_duplicate_updates(db):
    bot = SimpleNamespace(send_message=AsyncMock())
    user = User(id=7, first_name="<Alice>", is_bot=False)
    service = RatingService(db)
    await on_join(db, bot, -10, user)
    await service.configure(-10, "join", True)
    await on_join(db, bot, -10, user)
    bot.send_message.assert_not_called()

    await service.configure(-20, "join", True)
    await asyncio.gather(on_join(db, bot, -20, user), on_join(db, bot, -20, user))
    bot.send_message.assert_awaited_once()
    assert "&lt;Alice&gt;" in bot.send_message.call_args.args[1]
