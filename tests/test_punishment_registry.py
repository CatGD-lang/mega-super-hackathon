"""Реестр punishments: автоконвейер и кнопки проверки пишут санкции.

Без этих записей ``unmuteall``/``unbanall`` не видят наказания бота, а откат
нужен именно для ложных срабатываний автомодерации.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.repositories import Repositories
from app.services.actions import ModerationAction
from app.services.dedup import DedupCache
from app.services.moderation import ModerationRequest, ModerationService
from app.services.strikes import Punishment
from app.services.telegram_executor import TelegramActionExecutor

MANAGER = create_manager(load_ruleset())

REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"
FORCED_TEXT = "t.me/recruit_example/42"

CHAT_ID = -100777
USER_ID = 7
ADMIN_ID = 42
NOW = 1_800_000_000


class RecordingExecutor:
    def __init__(self) -> None:
        self.actions: list[ModerationAction] = []

    async def execute(self, action: ModerationAction) -> None:
        self.actions.append(action)


def build(db: aiosqlite.Connection) -> tuple[ModerationService, Repositories]:
    repos = Repositories.from_connection(db)
    service = ModerationService(
        MANAGER,
        repos,
        executor=RecordingExecutor(),
        dedup=DedupCache(ttl=0),
        clock=lambda: NOW,
    )
    return service, repos


def request(text: str, message_id: int = 100) -> ModerationRequest:
    return ModerationRequest(
        chat_id=CHAT_ID,
        message_id=message_id,
        user_id=USER_ID,
        text=text,
        username="tester",
    )


async def test_forced_auto_ban_is_recorded(db: aiosqlite.Connection) -> None:
    service, repos = build(db)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(request(FORCED_TEXT))

    assert outcome.punishment is Punishment.BAN
    records = await repos.punishments.list_for_user(CHAT_ID, USER_ID)
    assert [(r.kind, r.source) for r in records] == [("ban", "auto")]
    assert records[0].event_id == outcome.event_id
    active = await repos.punishments.list_active(CHAT_ID, USER_ID, now=NOW)
    assert [r.kind for r in active] == ["ban"]


async def test_auto_mute_on_limit_is_recorded_with_until(db: aiosqlite.Connection) -> None:
    service, repos = build(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(
        CHAT_ID,
        mode="auto",
        review_threshold=10,
        block_threshold=30,
        mute_duration=3600,
    )

    kinds = []
    for index in range(3):
        outcome = await service.handle(request(f"{REVIEW_TEXT} #{index}", message_id=100 + index))
        kinds.append(outcome.punishment)

    assert kinds == [Punishment.WARN, Punishment.WARN, Punishment.MUTE]
    records = await repos.punishments.list_for_user(CHAT_ID, USER_ID)
    # Счётчик варнов сбрасывается, но история остаётся для рейтинга.
    assert [(r.kind, r.source) for r in records] == [
        ("mute", "auto"), ("warn", "auto"), ("warn", "auto"),
    ]
    assert records[0].until == NOW + 3600


async def test_short_auto_mute_matches_notice_and_registry(db: aiosqlite.Connection) -> None:
    service, repos = build(db)
    bot = SimpleNamespace(
        delete_message=AsyncMock(return_value=True),
        restrict_chat_member=AsyncMock(return_value=True),
        send_message=AsyncMock(),
    )
    service.executor = TelegramActionExecutor(bot, notice_ttl=0, clock=lambda: NOW)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(
        CHAT_ID, mode="auto", review_threshold=10, block_threshold=30,
        max_warnings=1, mute_duration=15,
    )

    outcome = await service.handle(request(REVIEW_TEXT))

    assert outcome.punishment is Punishment.MUTE
    assert bot.restrict_chat_member.call_args.kwargs["until_date"] == NOW + 60
    assert "Срок: 1 мин" in bot.send_message.call_args.args[1]
    records = await repos.punishments.list_for_user(CHAT_ID, USER_ID)
    assert [(r.kind, r.until) for r in records] == [("mute", NOW + 60)]


@pytest.mark.parametrize(("duration", "until"), [(0, None), (15, NOW + 60)])
async def test_review_button_ban_is_recorded_as_manual(
    db: aiosqlite.Connection, duration: int, until: int | None,
) -> None:
    service, repos = build(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, ban_duration=duration)
    outcome = await service.handle(request(REVIEW_TEXT))
    assert outcome.review_event_id is not None

    resolution = await service.resolve_review(outcome.review_event_id, "ban", moderator_id=ADMIN_ID)

    assert resolution is not None
    records = await repos.punishments.list_for_user(CHAT_ID, USER_ID)
    assert [(r.kind, r.source, r.moderator_id) for r in records] == [("ban", "manual", ADMIN_ID)]
    assert records[0].until == until


async def test_review_keep_records_nothing(db: aiosqlite.Connection) -> None:
    service, repos = build(db)
    await repos.chats.get_or_create(CHAT_ID)
    outcome = await service.handle(request(REVIEW_TEXT))
    assert outcome.review_event_id is not None

    await service.resolve_review(outcome.review_event_id, "keep", moderator_id=ADMIN_ID)

    assert await repos.punishments.list_for_user(CHAT_ID, USER_ID) == []


async def test_unconfirmed_auto_ban_is_not_recorded(db: aiosqlite.Connection) -> None:
    class RejectedExecutor:
        async def execute(self, action: ModerationAction) -> bool:
            return False

    service, repos = build(db)
    service.executor = RejectedExecutor()
    outcome = await service.handle(request(FORCED_TEXT))
    assert outcome.punishment is Punishment.BAN
    assert await repos.punishments.list_for_user(CHAT_ID, USER_ID) == []
