"""Сервис модерации: решения, действия и запись в БД без Telegram."""

from __future__ import annotations

import aiosqlite
import pytest

from app.analysis.base import Verdict, VerdictAction
from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.repositories import Repositories
from app.services.actions import ActionKind, ModerationAction
from app.services.cooldown import Cooldown
from app.services.dedup import DedupCache
from app.services.moderation import ModerationRequest, ModerationService
from app.services.strikes import Punishment
from web import db_api

RULESET = load_ruleset()
MANAGER = create_manager(RULESET)

CLEAN_TEXT = "Привет! Как дела?"
REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"
FORCED_TEXT = "t.me/recruit_example/42"
HELP_TEXT = "Думаю о суициде, жизнь не имеет смысла"

CHAT_ID = -100123
USER_ID = 7


class RecordingExecutor:
    """Фейковый исполнитель: складывает действия в список."""

    def __init__(self) -> None:
        self.actions: list[ModerationAction] = []

    async def execute(self, action: ModerationAction) -> bool | None:
        self.actions.append(action)


def build_service(
    db: aiosqlite.Connection,
    *,
    executor: RecordingExecutor | None = None,
    dedup: DedupCache | None = None,
    notify_cooldown: Cooldown | None = None,
) -> tuple[ModerationService, Repositories]:
    repos = Repositories.from_connection(db)
    service = ModerationService(
        MANAGER,
        repos,
        executor=executor,
        dedup=dedup,
        notify_cooldown=notify_cooldown,
    )
    return service, repos


def make_request(text: str, **overrides: object) -> ModerationRequest:
    values: dict[str, object] = {
        "chat_id": CHAT_ID,
        "message_id": 100,
        "user_id": USER_ID,
        "text": text,
        "username": "tester",
    }
    values.update(overrides)
    return ModerationRequest(**values)  # type: ignore[arg-type]


async def test_clean_message_is_allowed(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(CLEAN_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.action is VerdictAction.ALLOW
    assert outcome.actions == ()
    assert outcome.event_id is None


async def test_review_mode_queues_message_without_punishment(
    db: aiosqlite.Connection,
) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.skipped is None
    assert outcome.punishment is Punishment.NONE
    assert [action.kind for action in outcome.actions] == [ActionKind.NOTIFY_ADMINS]
    assert outcome.review_event_id == outcome.event_id
    assert len(service.review) == 1

    event = await repos.events.get(outcome.event_id)  # type: ignore[arg-type]
    assert event is not None
    assert event.verdict == "review"
    assert event.message_id == 100


async def test_forced_block_bans_even_in_review_mode(db: aiosqlite.Connection) -> None:
    recorder = RecordingExecutor()
    service, repos = build_service(db, executor=recorder)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(FORCED_TEXT))

    assert outcome.punishment is Punishment.BAN
    assert [action.kind for action in outcome.actions] == [
        ActionKind.DELETE,
        ActionKind.BAN,
        ActionKind.NOTIFY_ADMINS,
    ]
    assert recorder.actions == list(outcome.actions)
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 1

    event = await repos.events.get(outcome.event_id)  # type: ignore[arg-type]
    assert event is not None
    assert event.action == "delete+ban+notify_admins"


async def test_auto_mode_deletes_review_without_strike(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.punishment is Punishment.NONE
    assert [action.kind for action in outcome.actions] == [
        ActionKind.DELETE,
        ActionKind.NOTIFY_ADMINS,
    ]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 0


@pytest.mark.parametrize("confirmed", [True, False, None])
async def test_quarantine_reports_only_confirmed_auto_deletion(db, confirmed) -> None:
    class Executor(RecordingExecutor):
        async def execute(self, action: ModerationAction) -> bool | None:
            self.actions.append(action)
            return confirmed if action.kind is ActionKind.DELETE else True

    executor = Executor()
    service, repos = build_service(db, executor=executor)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")
    await service.handle(make_request(CLEAN_TEXT, message_id=463))
    await service.handle(make_request(REVIEW_TEXT, message_id=464))

    (item,) = (await db_api.list_quarantine(db))["items"]
    assert item["message_id"] == 464
    assert item["action"] == "delete+notify_admins"
    assert ("auto_delete_confirmed_at" in item) is (confirmed is True)
    assert [a.message_id for a in executor.actions if a.kind is ActionKind.DELETE] == [464]
    assert "auto_delete_confirmed_at" not in (await db_api.list_events(db))["items"][0]


async def test_block_escalates_through_strikes(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db, dedup=DedupCache(ttl=0))
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(
        CHAT_ID,
        mode="auto",
        review_threshold=10,
        block_threshold=30,
    )

    punishments: list[Punishment] = []
    for index in range(4):
        outcome = await service.handle(make_request(f"{REVIEW_TEXT} #{index}"))
        assert outcome.verdict is not None
        assert outcome.verdict.action is VerdictAction.BLOCK
        punishments.append(outcome.punishment)

    assert punishments == [Punishment.WARN, Punishment.WARN, Punishment.MUTE, Punishment.BAN]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 4


async def test_self_harm_is_not_deleted_or_punished(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    outcome = await service.handle(make_request(HELP_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.no_punish is True
    assert [action.kind for action in outcome.actions] == [
        ActionKind.NOTIFY_ADMINS,
        ActionKind.SEND_HELP,
    ]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 0


async def test_disabled_chat_is_skipped(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, enabled=False)

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.skipped == "chat_disabled"
    assert outcome.actions == ()


async def test_mode_off_is_skipped(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="off")

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.skipped == "mode_off"


async def test_whitelisted_user_is_skipped(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.whitelist.add(CHAT_ID, USER_ID)

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.skipped == "whitelisted"


async def test_duplicate_message_is_skipped(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)

    first = await service.handle(make_request(CLEAN_TEXT))
    second = await service.handle(make_request(CLEAN_TEXT))

    assert first.skipped is None
    assert second.skipped == "duplicate"


async def test_duplicate_violation_is_deleted_without_a_second_strike(
    db: aiosqlite.Connection,
) -> None:
    """Повтор того же нарушения удаляется, но страйк за него не начисляется."""
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto", review_threshold=10, block_threshold=30)

    first = await service.handle(make_request(REVIEW_TEXT))
    second = await service.handle(make_request(REVIEW_TEXT))

    assert first.skipped is None
    assert first.punishment is Punishment.WARN
    assert second.skipped == "duplicate"
    assert second.punishment is Punishment.NONE
    assert [action.kind for action in second.actions] == [ActionKind.DELETE]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 1


class DegradedManager:
    """Ядро анализа не ответило: вердикт помечен degraded."""

    async def analyze(self, context: object) -> Verdict:
        return Verdict(score=50, action=VerdictAction.BLOCK, degraded=True)


async def test_degraded_analysis_goes_to_review_without_deleting_or_striking(
    db: aiosqlite.Connection,
) -> None:
    service, repos = build_service(db)
    service.manager = DegradedManager()  # type: ignore[assignment]
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.degraded is True
    assert outcome.verdict.action is VerdictAction.REVIEW
    assert outcome.review_event_id is not None
    assert outcome.punishment is Punishment.NONE
    assert ActionKind.DELETE not in [action.kind for action in outcome.actions]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 0


async def test_edit_policy_ignore_skips(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, edit_policy="ignore")

    outcome = await service.handle(make_request(CLEAN_TEXT, is_edit=True))

    assert outcome.skipped == "edit_ignored"


async def test_edit_policy_delete_removes_message(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, edit_policy="delete")

    outcome = await service.handle(make_request(CLEAN_TEXT, is_edit=True))

    assert outcome.verdict is not None
    assert [action.kind for action in outcome.actions] == [ActionKind.DELETE]


async def test_first_message_action_review_queues(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, first_message_action="review")

    outcome = await service.handle(make_request(CLEAN_TEXT, is_first_message=True))

    assert outcome.verdict is not None
    assert outcome.verdict.action is VerdictAction.REVIEW
    assert outcome.review_event_id is not None


async def test_first_message_action_block_deletes(db: aiosqlite.Connection) -> None:
    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto", first_message_action="block")

    outcome = await service.handle(make_request(CLEAN_TEXT, is_first_message=True))

    assert [action.kind for action in outcome.actions] == [
        ActionKind.DELETE,
        ActionKind.NOTIFY_ADMINS,
    ]
    assert outcome.punishment is Punishment.NONE


async def test_notify_cooldown_suppresses_repeat_notifications(
    db: aiosqlite.Connection,
) -> None:
    service, repos = build_service(
        db,
        dedup=DedupCache(ttl=0),
        notify_cooldown=Cooldown(interval=60),
    )
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(CHAT_ID, mode="auto")

    first = await service.handle(make_request(f"{REVIEW_TEXT} #1"))
    second = await service.handle(make_request(f"{REVIEW_TEXT} #2"))

    assert [action.kind for action in first.actions] == [
        ActionKind.DELETE,
        ActionKind.NOTIFY_ADMINS,
    ]
    assert [action.kind for action in second.actions] == [ActionKind.DELETE]
