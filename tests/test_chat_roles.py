"""Индекс ролей участников Telegram: админ/владелец не модерируется.

Проверяем три свойства, которые легко сломать:

* подтверждённый админ/владелец проходит мимо фильтров, варнов, событий и
  действий, но лента его сообщение всё равно захватывает;
* ошибка Telegram API не повышает обычного участника: он модерируется как
  обычно (fail-closed), а ошибочный ответ запоминается лишь на короткую
  паузу, чтобы не дёргать API на каждое сообщение;
* событие ``chat_member`` сразу применяет повышение и понижение, а устаревшая
  запись перепроверяется, а не считается админом вечно.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import aiosqlite
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Chat, ChatMemberUpdated, Message, Update, User

from app.bot import create_dispatcher
from app.db.repositories import Repositories
from app.services.chat_roles import ChatRoleIndex, is_admin_status, sender_is_chat_admin
from app.utils.settings import Settings

CHAT_ID = -100123
ADMIN_ID = 42
USER_ID = 7
FAKE_TOKEN = "123456789:" + "A" * 35
FORCED_TEXT = "t.me/recruit_example/42"
NOW = 1_700_000_000


def _user(user_id: int, name: str = "User") -> User:
    return User(id=user_id, is_bot=False, first_name=name)


def _chat_member(member: User, *, status: str) -> object:
    return SimpleNamespace(status=status, user=member)


class FakeBot:
    """Отвечает заготовленным членом чата; ошибку можно подсунуть как есть."""

    def __init__(self, member: object) -> None:
        self.member = member
        self.calls: list[tuple[int, int]] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        self.calls.append((chat_id, user_id))
        if isinstance(self.member, Exception):
            raise self.member
        return self.member


def _message(
    user_id: int = USER_ID,
    *,
    sender_chat: Chat | None = None,
    text: str | None = FORCED_TEXT,
) -> Message:
    return Message(
        message_id=10,
        date=datetime.fromtimestamp(NOW, UTC),
        chat=Chat(id=CHAT_ID, type="supergroup", title="Чат"),
        from_user=None if sender_chat is not None else _user(user_id),
        sender_chat=sender_chat,
        text=text,
    )


def _member_updated(user_id: int, old: str, new: str) -> ChatMemberUpdated:
    user = _user(user_id)
    return SimpleNamespace(  # type: ignore[return-value]
        chat=Chat(id=CHAT_ID, type="supergroup", title="Чат"),
        from_user=user,
        old_chat_member=_chat_member(user, status=old),
        new_chat_member=_chat_member(user, status=new),
    )


def _api_error() -> TelegramAPIError:
    return TelegramAPIError(method=None, message="Unauthorized")  # type: ignore[arg-type]


# --- правила статусов и анонимный админ ------------------------------------


def test_only_creator_and_administrator_are_admins() -> None:
    assert is_admin_status(ChatMemberStatus.CREATOR)
    assert is_admin_status(ChatMemberStatus.ADMINISTRATOR)
    for status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.RESTRICTED,
        ChatMemberStatus.LEFT,
        ChatMemberStatus.KICKED,
    ):
        assert not is_admin_status(status)


async def test_anonymous_admin_of_own_chat_is_admin_without_api() -> None:
    bot = FakeBot(_chat_member(_user(ADMIN_ID), status=ChatMemberStatus.CREATOR))
    message = _message(sender_chat=Chat(id=CHAT_ID, type="supergroup", title="Чат"))

    assert await sender_is_chat_admin(bot, message, None) is True  # type: ignore[arg-type]
    assert bot.calls == []


async def test_anonymous_post_from_foreign_channel_is_not_admin() -> None:
    bot = FakeBot(_chat_member(_user(ADMIN_ID), status=ChatMemberStatus.MEMBER))
    message = _message(sender_chat=Chat(id=-100999, type="channel", title="Канал"))

    assert await sender_is_chat_admin(bot, message, None) is False  # type: ignore[arg-type]


# --- сервис модерации: ранний bypass ---------------------------------------


async def test_verified_admin_bypasses_moderation(db: aiosqlite.Connection) -> None:
    from tests.test_moderation_service import build_service, make_request

    service, repos = build_service(db)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(FORCED_TEXT, sender_is_admin=True))

    assert outcome.skipped == "chat_admin"
    assert outcome.verdict is None
    assert outcome.actions == ()
    assert outcome.event_id is None
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 0


# --- индекс: кеш, ошибки, обновления ---------------------------------------


async def test_api_error_does_not_elevate_and_cools_down(
    db: aiosqlite.Connection,
) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot(_api_error())

    assert await sender_is_chat_admin(bot, _message(), repos.chat_roles) is False  # type: ignore[arg-type]
    row = await repos.chat_roles.get(CHAT_ID, USER_ID)
    # Ошибка не записала «админ»...
    assert row is not None and row.is_admin is False and row.status == "unknown"
    # ...и повторное сообщение не дёргает Telegram: пауза после сбоя.
    assert await sender_is_chat_admin(bot, _message(), repos.chat_roles) is False  # type: ignore[arg-type]
    assert len(bot.calls) == 1


async def test_promotion_then_demotion_apply_without_waiting_ttl(
    db: aiosqlite.Connection,
) -> None:
    repos = Repositories.from_connection(db)
    bot = FakeBot(_chat_member(_user(USER_ID), status=ChatMemberStatus.MEMBER))

    # Первый ответ — не админ; «повышение» приходит событием chat_member.
    assert await sender_is_chat_admin(bot, _message(), repos.chat_roles) is False  # type: ignore[arg-type]
    index = ChatRoleIndex(repos.chat_roles)
    await index.record_status(CHAT_ID, USER_ID, ChatMemberStatus.ADMINISTRATOR)
    assert await sender_is_chat_admin(bot, _message(), repos.chat_roles) is True  # type: ignore[arg-type]

    # Понижение тоже приходит событием и сразу снимает иммунитет.
    await index.record_status(CHAT_ID, USER_ID, ChatMemberStatus.MEMBER)
    assert await sender_is_chat_admin(bot, _message(), repos.chat_roles) is False  # type: ignore[arg-type]


async def test_stale_entry_is_refetched(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    now = {"value": 1_000.0}
    bot = FakeBot(_chat_member(_user(USER_ID), status=ChatMemberStatus.MEMBER))
    index = ChatRoleIndex(repos.chat_roles, ttl=60, clock=lambda: now["value"])

    # Свежая запись админа читается из БД, без запроса к API.
    await index.record_status(CHAT_ID, USER_ID, ChatMemberStatus.CREATOR)
    assert await index.is_admin(bot, CHAT_ID, USER_ID) is True  # type: ignore[arg-type]
    assert bot.calls == []

    # Спустя TTL запись перепроверяется: Telegram уже говорит «участник».
    now["value"] += 61
    assert await index.is_admin(bot, CHAT_ID, USER_ID) is False  # type: ignore[arg-type]
    assert bot.calls == [(CHAT_ID, USER_ID)]


async def test_no_bot_means_not_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    assert await sender_is_chat_admin(None, _message(), repos.chat_roles) is False


async def test_fresh_member_entry_is_used_without_api(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chat_roles.set(CHAT_ID, USER_ID, "member", is_admin=False, now=int(time.time()))
    bot = FakeBot(_chat_member(_user(USER_ID), status=ChatMemberStatus.ADMINISTRATOR))

    # Свежая запись «участник» свежее ответа API: админом не становится.
    assert await sender_is_chat_admin(bot, _message(), repos.chat_roles) is False  # type: ignore[arg-type]
    assert bot.calls == []


# --- chat_member обновляет индекс ------------------------------------------


async def test_member_update_records_role(db: aiosqlite.Connection) -> None:
    from app.handlers.members import on_member_update

    repos = Repositories.from_connection(db)
    bot = SimpleNamespace(id=999)

    await on_member_update(
        _member_updated(USER_ID, ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR),
        bot,  # type: ignore[arg-type]
        repos,
    )
    row = await repos.chat_roles.get(CHAT_ID, USER_ID)
    assert row is not None and row.is_admin is True

    await on_member_update(
        _member_updated(USER_ID, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER),
        bot,  # type: ignore[arg-type]
        repos,
    )
    row = await repos.chat_roles.get(CHAT_ID, USER_ID)
    assert row is not None and row.is_admin is False


async def test_member_leaving_drops_admin_entry(db: aiosqlite.Connection) -> None:
    from app.handlers.members import on_member_update

    repos = Repositories.from_connection(db)
    bot = SimpleNamespace(id=999)
    await repos.chat_roles.set(
        CHAT_ID, USER_ID, ChatMemberStatus.ADMINISTRATOR, is_admin=True, now=int(time.time())
    )

    await on_member_update(  # type: ignore[arg-type]
        _member_updated(USER_ID, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.LEFT), bot, repos
    )

    assert await repos.chat_roles.get(CHAT_ID, USER_ID) is None


# --- сквозной путь: лента захватывает админа, модерация молчит --------------


async def _rows(conn: aiosqlite.Connection, sql: str) -> list[aiosqlite.Row]:
    async with conn.execute(sql) as cur:
        return list(await cur.fetchall())


async def test_feed_captures_but_moderation_skips_verified_admin(
    db: aiosqlite.Connection,
) -> None:
    from tests.test_feed_capture import bind_chat

    await bind_chat(db, chat_id=CHAT_ID)
    repos = Repositories.from_connection(db)
    await repos.chat_roles.set(
        CHAT_ID, ADMIN_ID, ChatMemberStatus.CREATOR, is_admin=True, now=int(time.time())
    )

    dispatcher = create_dispatcher(db, Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()))
    bot = SimpleNamespace(
        id=999,
        _me=SimpleNamespace(username="ModBot", active_usernames=None),
    )
    message = _message(ADMIN_ID, text=FORCED_TEXT).model_copy(update={"date": datetime.now(UTC)})

    await dispatcher.feed_update(bot, Update(update_id=1, message=message))  # type: ignore[arg-type]

    # Лента захватила сообщение админа...
    feed = await _rows(db, "SELECT * FROM message_feed")
    assert [row["text"] for row in feed] == [FORCED_TEXT]
    # ...а модерация не записала ни события, ни варна.
    assert await _rows(db, "SELECT * FROM events") == []
    assert await repos.warnings.count_active(CHAT_ID, ADMIN_ID) == 0


async def test_same_text_from_regular_member_is_moderated(db: aiosqlite.Connection) -> None:
    """Контрольный случай: тот же текст обычного участника модерация ловит."""
    from tests.test_feed_capture import bind_chat

    await bind_chat(db, chat_id=CHAT_ID)
    repos = Repositories.from_connection(db)
    await repos.chat_roles.set(
        CHAT_ID, USER_ID, ChatMemberStatus.MEMBER, is_admin=False, now=int(time.time())
    )

    dispatcher = create_dispatcher(db, Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()))
    bot = SimpleNamespace(
        id=999,
        _me=SimpleNamespace(username="ModBot", active_usernames=None),
    )

    await dispatcher.feed_update(  # type: ignore[arg-type]
        bot, Update(update_id=1, message=_message(USER_ID, text=FORCED_TEXT))
    )

    events = await _rows(db, "SELECT * FROM events")
    assert [row["verdict"] for row in events] == ["block"]
    assert await repos.warnings.count_active(CHAT_ID, USER_ID) == 1
