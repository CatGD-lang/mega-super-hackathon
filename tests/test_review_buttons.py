"""Ручная проверка: клавиатура, решения админа и callback-хендлер."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.pg.moderation import PgStore
from app.db.repositories import Repositories
from app.handlers.admin import on_review_callback
from app.keyboards.admin import parse_review_callback, review_keyboard
from app.services.actions import ActionKind, ModerationAction
from app.services.moderation import ModerationRequest, ModerationService
from app.services.staff import AUDITOR, MODERATOR
from app.texts import ru

RULESET = load_ruleset()
MANAGER = create_manager(RULESET)

REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"

CHAT_ID = -100500
USER_ID = 77
ADMIN_ID = 42


class RecordingExecutor:
    def __init__(self) -> None:
        self.actions: list[ModerationAction] = []

    async def execute(self, action: ModerationAction) -> None:
        self.actions.append(action)


def build_service(
    db: aiosqlite.Connection,
) -> tuple[ModerationService, Repositories, RecordingExecutor]:
    repos = Repositories.from_connection(db)
    recorder = RecordingExecutor()
    service = ModerationService(MANAGER, repos, executor=recorder)
    return service, repos, recorder


async def queue_review(
    service: ModerationService,
    repos: Repositories,
    recorder: RecordingExecutor,
) -> int:
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    outcome = await service.handle(
        ModerationRequest(
            chat_id=CHAT_ID,
            message_id=100,
            user_id=USER_ID,
            text=REVIEW_TEXT,
            username="tester",
        )
    )
    assert outcome.review_event_id is not None
    # Уведомление о проверке — тоже действие; дальше проверяем только решение.
    recorder.actions.clear()
    return outcome.review_event_id


def test_review_keyboard_carries_event_id() -> None:
    rows = review_keyboard(42)
    data = [callback for row in rows for _, callback in row]
    assert data
    assert all(value.startswith("review:") and value.endswith(":42") for value in data)
    assert len({value.split(":")[1] for value in data}) == len(data)


def test_parse_review_callback() -> None:
    assert parse_review_callback("review:ban:42") == ("ban", 42)
    assert parse_review_callback("review:whitelist:7") == ("whitelist", 7)
    assert parse_review_callback("review:unknown:42") is None
    assert parse_review_callback("review:ban:not-a-number") is None
    assert parse_review_callback("review:ban:9223372036854775808") is None
    assert parse_review_callback("review:ban:²") is None
    assert parse_review_callback("plain") is None
    assert parse_review_callback("") is None


async def test_review_notification_has_buttons(db: aiosqlite.Connection) -> None:
    service, repos, _ = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(
        ModerationRequest(
            chat_id=CHAT_ID,
            message_id=100,
            user_id=USER_ID,
            text=REVIEW_TEXT,
            username="tester",
        )
    )

    notify = next(action for action in outcome.actions if action.kind is ActionKind.NOTIFY_ADMINS)
    assert notify.keyboard
    callbacks = [data for row in notify.keyboard for _, data in row]
    assert all(value.endswith(f":{outcome.event_id}") for value in callbacks)


async def test_keep_closes_review_without_actions(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(event_id, "keep", moderator_id=ADMIN_ID)

    assert resolution is not None
    assert resolution.applied is True
    assert resolution.actions == ()
    assert recorder.actions == []
    assert len(service.review) == 0
    event = await repos.events.get(event_id)
    assert event is not None
    assert event.action == "manual:keep"


async def test_delete_decision_removes_message(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(event_id, "delete", moderator_id=ADMIN_ID)

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [ActionKind.DELETE]
    assert recorder.actions == list(resolution.actions)
    assert recorder.actions[0].message_id == 100
    assert len(service.review) == 0


async def test_ban_decision_uses_chat_duration(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)
    await repos.chats.update(CHAT_ID, ban_duration=86400)

    resolution = await service.resolve_review(event_id, "ban", moderator_id=ADMIN_ID)

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [
        ActionKind.DELETE,
        ActionKind.BAN,
    ]
    assert recorder.actions[-1].duration == 86400
    assert recorder.actions[-1].user_id == USER_ID


async def test_warn_decision_adds_warning(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(event_id, "warn", moderator_id=ADMIN_ID)

    assert resolution is not None
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 1


async def test_whitelist_decision_trusts_author(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(event_id, "whitelist", moderator_id=ADMIN_ID)

    assert resolution is not None
    assert resolution.applied is True
    assert await repos.whitelist.is_whitelisted(CHAT_ID, USER_ID)
    event = await repos.events.get(event_id)
    assert event is not None
    assert event.action == "manual:whitelist"


async def test_repeated_click_is_ignored(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    first = await service.resolve_review(event_id, "delete")
    second = await service.resolve_review(event_id, "ban")

    assert first is not None
    assert second is None
    # Второй клик не должен банить: сработала только первая команда.
    assert [action.kind for action in recorder.actions] == [ActionKind.DELETE]


async def test_resolution_survives_restart(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)
    # Новый процесс: очередь в памяти пуста, событие осталось в БД.
    restarted = ModerationService(MANAGER, repos)
    restarted.review.clear()

    resolution = await restarted.resolve_review(event_id, "delete")

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [ActionKind.DELETE]


async def test_unknown_action_raises(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    try:
        await service.resolve_review(event_id, "explode")
    except ValueError as exc:
        assert "explode" in str(exc)
    else:  # pragma: no cover - защита от регресса
        raise AssertionError("ожидался ValueError")


class FakeCallbackMessage:
    def __init__(self, text: str = "На проверку") -> None:
        self.text = text
        self.edits: list[str] = []
        self.markups: list[object] = []

    async def edit_text(self, text: str, reply_markup: object = None) -> None:
        self.text = text
        self.edits.append(text)

    async def edit_reply_markup(self, reply_markup: object = None) -> None:
        self.markups.append(reply_markup)


class FakeCallback:
    def __init__(self, data: str, *, user_id: int = ADMIN_ID) -> None:
        self.id = "callback-1"
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = FakeCallbackMessage()
        self.answers: list[tuple[str | None, bool]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False, **_: object) -> None:
        self.answers.append((text, show_alert))


class FakeBot:
    def __init__(self, status: str = "administrator") -> None:
        self.status = status

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        return SimpleNamespace(status=self.status)


async def test_callback_applies_decision(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)
    callback = FakeCallback(f"review:delete:{event_id}")

    await on_review_callback(callback, FakeBot(), service, repos)  # type: ignore[arg-type]

    assert [action.kind for action in recorder.actions] == [ActionKind.DELETE]
    assert callback.message.edits
    assert "Решение" in callback.message.edits[-1]
    assert callback.answers[-1] == (ru.REVIEW_DELETE_DONE, False)


async def test_callback_requires_chat_admin(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)
    callback = FakeCallback(f"review:ban:{event_id}", user_id=USER_ID)

    await on_review_callback(callback, FakeBot(status="member"), service, repos)  # type: ignore[arg-type]

    assert recorder.actions == []
    assert len(service.review) == 1
    assert callback.answers[-1] == (ru.ADMIN_ONLY, True)


@pytest.mark.parametrize("role", [MODERATOR, AUDITOR])
async def test_callback_uses_staff_facet_without_db(role: str) -> None:
    callback = FakeCallback("review:delete:1")
    staff = SimpleNamespace(
        get_role=AsyncMock(return_value=role),
        set_role=AsyncMock(),
        remove=AsyncMock(),
        list=AsyncMock(),
    )
    repos = SimpleNamespace(
        staff=staff,
        queue_store=SimpleNamespace(get_review_chat=AsyncMock(return_value=CHAT_ID)),
    )
    service = SimpleNamespace(resolve_review=AsyncMock(return_value=None))

    await on_review_callback(callback, FakeBot(status="member"), service, repos)

    staff.get_role.assert_awaited_once_with(CHAT_ID, ADMIN_ID)
    if role == MODERATOR:
        service.resolve_review.assert_awaited_once_with(1, "delete", moderator_id=ADMIN_ID)
    else:
        service.resolve_review.assert_not_awaited()
        assert callback.answers == [(ru.ADMIN_ONLY, True)]


async def test_callback_for_stale_event(db: aiosqlite.Connection) -> None:
    service, repos, _ = build_service(db)
    callback = FakeCallback("review:keep:999")

    await on_review_callback(callback, FakeBot(), service, repos)  # type: ignore[arg-type]

    assert callback.answers[-1] == (ru.REVIEW_STALE, True)
    assert callback.message.markups == [None]


@pytest.mark.parametrize("status", ["member", "administrator"])
async def test_pg_review_callback_checks_origin_chat_from_store(status: str) -> None:
    conn = SimpleNamespace(
        fetch=AsyncMock(return_value=[{"chat_id": CHAT_ID}]), fetchval=AsyncMock(return_value=None)
    )
    repos = PgStore(conn)
    moderation = SimpleNamespace(
        resolve_review=AsyncMock(return_value=SimpleNamespace(applied=True, event_id=42))
    )
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status=status)))
    callback = FakeCallback("review:keep:42")
    callback.message.chat = SimpleNamespace(id=-100777)

    await on_review_callback(callback, bot, moderation, repos)

    conn.fetch.assert_awaited_once_with("SELECT chat_id FROM events WHERE id = $1 LIMIT 2", 42)
    bot.get_chat_member.assert_awaited_once_with(CHAT_ID, ADMIN_ID)
    if status == "administrator":
        conn.fetchval.assert_not_awaited()
        moderation.resolve_review.assert_awaited_once_with(42, "keep", moderator_id=ADMIN_ID)
        assert callback.answers == [(ru.REVIEW_KEEP_DONE, False)]
    else:
        conn.fetchval.assert_awaited_once_with(
            "SELECT role FROM staff WHERE chat_id = $1 AND user_id = $2", CHAT_ID, ADMIN_ID
        )
        moderation.resolve_review.assert_not_awaited()
        assert callback.answers == [(ru.ADMIN_ONLY, True)]


async def test_pg_review_callback_rejects_ambiguous_event_id() -> None:
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[{"chat_id": CHAT_ID}] * 2))
    bot = SimpleNamespace(get_chat_member=AsyncMock())
    moderation = SimpleNamespace(resolve_review=AsyncMock())
    callback = FakeCallback("review:keep:42")

    await on_review_callback(callback, bot, moderation, PgStore(conn))

    bot.get_chat_member.assert_not_awaited()
    moderation.resolve_review.assert_not_awaited()
    assert callback.answers == [(ru.REVIEW_STALE, True)]
