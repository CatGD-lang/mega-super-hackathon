"""Регрессия: решение по кнопкам ручной проверки идёт через callback_data.

Кнопки в Telegram возвращаются боту строкой ``review:<action>:<event_id>``.
``str.split`` создаёт **новые** строки, они не интернированы, поэтому
сравнение действия по идентичности (``action is WHITELIST``) всегда ложно.
На этом ломались все кнопки: «Оставить» удалял сообщение, «Белый список»
не добавлял в белый список, «Варн» не выдавал предупреждение, а мут и бан
уходили без срока (``until_date=None`` — навсегда).

Тесты ниже берут callback_data прямо из ``review_keyboard`` и разбирают её
``parse_review_callback`` — ровно так, как это делает обработчик. Литералы
в тестах не годятся: они интернируются и маскируют дефект.
"""

from __future__ import annotations

import aiosqlite

from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.repositories import Repositories
from app.keyboards.admin import (
    BAN,
    DELETE,
    KEEP,
    KICK,
    MUTE,
    WARN,
    WHITELIST,
    parse_review_callback,
    review_keyboard,
)
from app.services.actions import ActionKind, ModerationAction
from app.services.moderation import ModerationRequest, ModerationService

RULESET = load_ruleset()
MANAGER = create_manager(RULESET)

REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"

CHAT_ID = -100501
USER_ID = 78
ADMIN_ID = 43
MESSAGE_ID = 100
MUTE_DURATION = 3600
BAN_DURATION = 86400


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
    """Довести сообщение до ручной проверки и вернуть id события."""
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.chats.update(
        CHAT_ID,
        mute_duration=MUTE_DURATION,
        ban_duration=BAN_DURATION,
    )
    outcome = await service.handle(
        ModerationRequest(
            chat_id=CHAT_ID,
            message_id=MESSAGE_ID,
            user_id=USER_ID,
            text=REVIEW_TEXT,
            username="tester",
        )
    )
    assert outcome.review_event_id is not None
    # Уведомление админам — тоже действие исполнителя; дальше смотрим
    # только решение.
    recorder.actions.clear()
    return outcome.review_event_id


def callback_action(event_id: int, action: str) -> str:
    """Взять callback_data нужной кнопки из клавиатуры и разобрать её.

    Возвращает действие уже как объект ``str`` из ``split`` — то есть
    неинтернированную строку, как в реальном апдейте Telegram.
    """
    for row in review_keyboard(event_id):
        for _, data in row:
            parsed = parse_review_callback(data)
            assert parsed is not None
            if parsed[0] == action:
                return parsed[0]
    raise AssertionError(f"кнопки {action!r} нет в клавиатуре проверки")


async def test_keyboard_covers_all_review_actions() -> None:
    actions = set()
    for row in review_keyboard(1):
        for _, data in row:
            parsed = parse_review_callback(data)
            assert parsed is not None
            actions.add(parsed[0])

    assert actions == {KEEP, DELETE, WARN, MUTE, KICK, BAN, WHITELIST}


async def test_callback_data_action_is_not_interned() -> None:
    """Страховка от возврата к ``is``: строки из callback_data не интернированы."""
    first = callback_action(1, MUTE)
    second = callback_action(1, MUTE)

    assert first == second
    assert first is not second


async def test_keep_from_callback_keeps_message(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, KEEP), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert resolution.applied is True
    assert resolution.actions == ()
    assert recorder.actions == []
    event = await repos.events.get(event_id)
    assert event is not None
    assert event.action == "manual:keep"


async def test_delete_from_callback_removes_message(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, DELETE), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [ActionKind.DELETE]
    assert recorder.actions[0].message_id == MESSAGE_ID


async def test_warn_from_callback_adds_warning(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, WARN), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [ActionKind.DELETE]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 1


async def test_whitelist_from_callback_trusts_author(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, WHITELIST), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert resolution.applied is True
    assert resolution.actions == ()
    assert recorder.actions == []
    assert await repos.whitelist.is_whitelisted(CHAT_ID, USER_ID)


async def test_mute_from_callback_uses_chat_duration(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, MUTE), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [
        ActionKind.DELETE,
        ActionKind.MUTE,
    ]
    assert recorder.actions[-1].duration == MUTE_DURATION
    assert recorder.actions[-1].user_id == USER_ID


async def test_ban_from_callback_uses_chat_duration(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, BAN), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [
        ActionKind.DELETE,
        ActionKind.BAN,
    ]
    assert recorder.actions[-1].duration == BAN_DURATION


async def test_kick_from_callback_has_no_duration(db: aiosqlite.Connection) -> None:
    service, repos, recorder = build_service(db)
    event_id = await queue_review(service, repos, recorder)

    resolution = await service.resolve_review(
        event_id, callback_action(event_id, KICK), moderator_id=ADMIN_ID
    )

    assert resolution is not None
    assert [action.kind for action in resolution.actions] == [
        ActionKind.DELETE,
        ActionKind.KICK,
    ]
    # Кик — разовый бан со снятием: срок не задаётся.
    assert recorder.actions[-1].duration == 0
