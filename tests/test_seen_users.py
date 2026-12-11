"""seen_users: middleware сообщений и обработчик chat_member на фейках и временной БД."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import aiosqlite
import pytest
from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.types import Chat, ChatMemberUpdated, Message, Update, User

from app.bot import create_dispatcher
from app.db.repositories import Repositories
from app.handlers.members import on_member_update
from app.middlewares.seen_users import SeenUsersMiddleware
from app.utils.settings import Settings

FAKE_TOKEN = "123456789:" + "A" * 35
CHAT_ID = -1001
BOT_ID = 999


def make_message(
    *,
    user: User | None,
    chat_type: str = "supergroup",
    new_members: list[User] | None = None,
    text: str | None = "привет",
) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=CHAT_ID, type=chat_type, title="Чат"),
        from_user=user,
        text=text,
        new_chat_members=new_members,
    )


def human(user_id: int = 7, username: str | None = "alice", name: str = "Alice") -> User:
    return User(id=user_id, is_bot=False, first_name=name, username=username)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Handler:
    """Следующий в цепочке: считает вызовы и возвращает маркер."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, event: object, data: dict) -> str:
        self.calls += 1
        return "handled"


class FakeSeen:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[int, int, dict]] = []
        self.known: set[int] = set()

    async def touch(self, chat_id: int, user_id: int, **kwargs: object) -> bool:
        if self.fail:
            raise RuntimeError("база недоступна")
        self.calls.append((chat_id, user_id, kwargs))
        is_new = user_id not in self.known
        self.known.add(user_id)
        return is_new


def fake_repos(seen: FakeSeen) -> object:
    return SimpleNamespace(seen_users=seen)


async def test_group_message_touches_author_and_passes_through() -> None:
    seen, handler = FakeSeen(), Handler()
    middleware = SeenUsersMiddleware()
    result = await middleware(handler, make_message(user=human()), {"repos": fake_repos(seen)})
    assert result == "handled"
    assert handler.calls == 1
    assert seen.calls == [
        (CHAT_ID, 7, {"username": "alice", "full_name": "Alice", "joined": False})
    ]


@pytest.mark.parametrize("chat_type", ["private", "channel"])
async def test_non_group_chats_are_ignored(chat_type: str) -> None:
    seen, handler = FakeSeen(), Handler()
    await SeenUsersMiddleware()(
        handler, make_message(user=human(), chat_type=chat_type), {"repos": fake_repos(seen)}
    )
    assert seen.calls == []
    assert handler.calls == 1


async def test_bots_and_missing_author_are_ignored() -> None:
    seen, handler = FakeSeen(), Handler()
    middleware = SeenUsersMiddleware()
    data = {"repos": fake_repos(seen)}
    bot_user = User(id=5, is_bot=True, first_name="Bot")
    await middleware(handler, make_message(user=bot_user), data)
    await middleware(handler, make_message(user=None), data)
    assert seen.calls == []
    assert handler.calls == 2


async def test_non_message_event_and_missing_repos_pass_through() -> None:
    seen, handler = FakeSeen(), Handler()
    middleware = SeenUsersMiddleware()
    assert await middleware(handler, Update(update_id=1), {"repos": fake_repos(seen)}) == "handled"
    assert await middleware(handler, make_message(user=human()), {}) == "handled"
    assert seen.calls == []
    assert handler.calls == 2


async def test_new_chat_members_are_marked_joined() -> None:
    seen, handler = FakeSeen(), Handler()
    newcomer = human(8, "bob", "Bob")
    robot = User(id=6, is_bot=True, first_name="Robot")
    message = make_message(user=human(), new_members=[newcomer, robot], text=None)
    await SeenUsersMiddleware()(handler, message, {"repos": fake_repos(seen)})
    assert [(user_id, kw["joined"]) for _, user_id, kw in seen.calls] == [(8, True), (7, False)]


async def test_database_error_does_not_break_handling(caplog: pytest.LogCaptureFixture) -> None:
    seen, handler = FakeSeen(fail=True), Handler()
    with caplog.at_level("ERROR"):
        result = await SeenUsersMiddleware()(
            handler, make_message(user=human()), {"repos": fake_repos(seen)}
        )
    assert result == "handled"
    assert handler.calls == 1
    assert "seen_users" in caplog.text


async def test_failed_touch_is_retried_on_next_message() -> None:
    seen, handler = FakeSeen(fail=True), Handler()
    middleware = SeenUsersMiddleware()
    data = {"repos": fake_repos(seen)}
    await middleware(handler, make_message(user=human()), data)
    seen.fail = False
    await middleware(handler, make_message(user=human()), data)
    assert len(seen.calls) == 1


async def test_repeated_touch_is_debounced_until_interval_or_change() -> None:
    clock = Clock()
    seen, handler = FakeSeen(), Handler()
    middleware = SeenUsersMiddleware(interval=60, clock=clock)
    data = {"repos": fake_repos(seen)}

    await middleware(handler, make_message(user=human()), data)
    clock.now = 30
    await middleware(handler, make_message(user=human()), data)
    assert len(seen.calls) == 1  # то же имя, окно не прошло

    await middleware(handler, make_message(user=human(username="alice2")), data)
    assert len(seen.calls) == 2  # ник сменился - пишем сразу

    clock.now = 100
    await middleware(handler, make_message(user=human(username="alice2")), data)
    assert len(seen.calls) == 3  # окно прошло - обновляем last_seen
    assert handler.calls == 4


async def test_first_message_flag_is_true_for_new_author() -> None:
    """Политика первого сообщения читает флаг из данных middleware."""
    seen, handler = FakeSeen(), Handler()
    middleware = SeenUsersMiddleware()
    data = {"repos": fake_repos(seen)}

    await middleware(handler, make_message(user=human()), data)

    assert data["seen_user_is_new"] is True


async def test_first_message_flag_is_false_for_returning_author() -> None:
    clock = Clock()
    seen, handler = FakeSeen(), Handler()
    # interval=0: антидребезг не мешает второму касанию дойти до репозитория.
    middleware = SeenUsersMiddleware(interval=0, clock=clock)
    data = {"repos": fake_repos(seen)}

    await middleware(handler, make_message(user=human()), data)
    clock.now = 5
    await middleware(handler, make_message(user=human()), data)

    assert data["seen_user_is_new"] is False


async def test_cache_evicts_oldest_tenth_instead_of_clearing() -> None:
    """При переполнении кеша уходят самые старые записи, а не весь кеш."""
    clock = Clock()
    seen = FakeSeen()
    middleware = SeenUsersMiddleware(interval=60, clock=clock, max_cache=10)
    data = {"repos": fake_repos(seen)}

    for user_id in range(10):
        clock.now = float(user_id)
        await middleware(Handler(), make_message(user=human(user_id)), data)
    assert len(middleware._cache) == 10

    clock.now = 100.0
    await middleware(Handler(), make_message(user=human(99)), data)

    assert len(middleware._cache) == 10
    assert (CHAT_ID, 0) not in middleware._cache  # самый старый вытеснен
    assert (CHAT_ID, 99) in middleware._cache


async def test_message_is_stored_in_real_db(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await SeenUsersMiddleware()(Handler(), make_message(user=human()), {"repos": repos})
    row = await repos.seen_users.get(CHAT_ID, 7)
    assert row is not None
    assert (row.username, row.full_name, row.joined_at) == ("alice", "Alice", None)
    assert row.first_seen == row.last_seen
    found = await repos.seen_users.find_by_username(CHAT_ID, "@ALICE")
    assert found is not None and found.user_id == 7


# --- chat_member -----------------------------------------------------------


def member(status: ChatMemberStatus, user: User, **extra: object) -> object:
    return SimpleNamespace(status=status, user=user, **extra)


def member_update(old: object, new: object) -> ChatMemberUpdated:
    return SimpleNamespace(  # type: ignore[return-value]
        chat=SimpleNamespace(id=CHAT_ID), old_chat_member=old, new_chat_member=new
    )


async def test_chat_member_join_sets_joined_at(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    user = human(8, "bob", "Bob")
    event = member_update(
        member(ChatMemberStatus.LEFT, user), member(ChatMemberStatus.MEMBER, user)
    )
    await on_member_update(event, SimpleNamespace(id=BOT_ID), repos)  # type: ignore[arg-type]
    row = await repos.seen_users.get(CHAT_ID, 8)
    assert row is not None
    assert row.joined_at is not None
    assert row.username == "bob"


async def test_chat_member_without_join_keeps_joined_at_empty(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    user = human(8, "bob", "Bob")
    # Повышение в админы: был участником, вступлением это не считается.
    event = member_update(
        member(ChatMemberStatus.MEMBER, user), member(ChatMemberStatus.ADMINISTRATOR, user)
    )
    await on_member_update(event, SimpleNamespace(id=BOT_ID), repos)  # type: ignore[arg-type]
    row = await repos.seen_users.get(CHAT_ID, 8)
    assert row is not None and row.joined_at is None


async def test_chat_member_restricted_counts_by_is_member() -> None:
    seen = FakeSeen()
    repos = fake_repos(seen)
    user = human(8)
    bot = SimpleNamespace(id=BOT_ID)
    left = member(ChatMemberStatus.LEFT, user)
    muted_in = member(ChatMemberStatus.RESTRICTED, user, is_member=True)
    muted_out = member(ChatMemberStatus.RESTRICTED, user, is_member=False)
    await on_member_update(member_update(left, muted_in), bot, repos)  # type: ignore[arg-type]
    await on_member_update(member_update(muted_out, muted_in), bot, repos)  # type: ignore[arg-type]
    await on_member_update(member_update(muted_in, muted_out), bot, repos)  # type: ignore[arg-type]
    assert [kw["joined"] for _, _, kw in seen.calls] == [True, True, False]


async def test_chat_member_ignores_bots_and_survives_db_errors() -> None:
    seen = FakeSeen()
    bot = SimpleNamespace(id=BOT_ID)
    other_bot = User(id=5, is_bot=True, first_name="Bot")
    event = member_update(
        member(ChatMemberStatus.LEFT, other_bot), member(ChatMemberStatus.MEMBER, other_bot)
    )
    await on_member_update(event, bot, fake_repos(seen))  # type: ignore[arg-type]
    assert seen.calls == []

    user = human(8)
    event = member_update(
        member(ChatMemberStatus.LEFT, user), member(ChatMemberStatus.MEMBER, user)
    )
    await on_member_update(event, bot, fake_repos(FakeSeen(fail=True)))  # type: ignore[arg-type]


# --- сборка: middleware и роутер подключены ---------------------------------


async def test_dispatcher_records_group_authors_and_routes_chat_member(
    db: aiosqlite.Connection,
) -> None:
    dispatcher = create_dispatcher(db, Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()))
    assert "chat_member" in dispatcher.resolve_used_update_types()
    assert "my_chat_member" in dispatcher.resolve_used_update_types()

    bot = Bot(token=FAKE_TOKEN)
    bot._me = SimpleNamespace(username="ModBot", active_usernames=None)  # type: ignore[assignment]
    try:
        # Обычный текст без команды: модерация в режиме по умолчанию ничего не отправляет в сеть.
        update = Update(update_id=1, message=make_message(user=human(7, "alice", "Alice")))
        await dispatcher.feed_update(bot, update)
    finally:
        await bot.session.close()
    repos = Repositories.from_connection(db)
    row = await repos.seen_users.get(CHAT_ID, 7)
    assert row is not None and row.username == "alice"
