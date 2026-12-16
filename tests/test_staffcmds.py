"""Команды сотрудников staff / staffadd / staffdel и права ролей moderator и auditor."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock

import aiosqlite
import asyncpg
import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import CommandObject
from aiogram.types import Chat, Message, Update, User

from app.commands import SPEC_FLAG, Access, get_spec
from app.db.pg.moderation import PgStore
from app.db.repositories import Repositories
from app.filters.roles import resolve_access
from app.handlers.manual import cmd_ban
from app.handlers.staffcmds import cmd_staff, cmd_staffadd, cmd_staffdel
from app.middlewares.command_gate import CommandGate
from app.middlewares.context import ContextMiddleware
from app.middlewares.throttle import ThrottleMiddleware
from app.services.staff import AUDITOR, MODERATOR, StaffRepository
from app.texts import ru
from app.utils.settings import Settings

CHAT_ID = -1001
OTHER_CHAT = -1002
ADMIN = 1
BOT_ID = 999
USER = 5
ADM = Access.ADMIN


class FakeMessage:
    def __init__(
        self,
        text: str,
        *,
        sender: int = ADMIN,
        chat_id: int = CHAT_ID,
        reply_user: SimpleNamespace | None = None,
    ) -> None:
        self.chat = SimpleNamespace(id=chat_id, type="supergroup", title="Чат")
        self.from_user = SimpleNamespace(id=sender)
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
    def __init__(self) -> None:
        self.id = BOT_ID
        self.admins = {ADMIN}
        self.calls: list[str] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        if user_id == BOT_ID:
            return SimpleNamespace(
                status="administrator", can_restrict_members=True, can_delete_messages=True
            )
        return SimpleNamespace(status="administrator" if user_id in self.admins else "member")

    async def ban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append("ban_chat_member")
        return True

    async def get_chat(self, chat_id: int) -> object:
        return SimpleNamespace(permissions=None)


class FakeExecutor:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def execute(self, action: Any) -> None:
        self.texts.append(action.text)


def user(user_id: int = USER, *, is_bot: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username="bob", full_name="Боб", is_bot=is_bot)


async def run(
    handler: Any,
    message: FakeMessage,
    db: aiosqlite.Connection,
    bot: FakeBot | None = None,
    *,
    access: Access | None = ADM,
) -> FakeExecutor:
    bot = bot or FakeBot()
    mod = SimpleNamespace(executor=FakeExecutor())
    repos = Repositories.from_connection(db)
    if handler is cmd_staff:
        await handler(message, bot, repos, db, mod, access)
    else:
        await handler(message, CommandObject(args=message.args), bot, repos, db, mod, access)
    return mod.executor


# --- права вызова ------------------------------------------------------------

HANDLERS = {"staff": cmd_staff, "staffadd": cmd_staffadd, "staffdel": cmd_staffdel}


@pytest.mark.parametrize("name", HANDLERS)
def test_commands_are_admin_only_and_implemented(name: str) -> None:
    spec = get_spec(name)

    assert spec.implemented
    assert spec.access is Access.ADMIN


@pytest.mark.parametrize("name", HANDLERS)
@pytest.mark.parametrize("access", [Access.ALL, Access.AUDITOR, Access.MODERATOR])
async def test_only_telegram_admins_manage_staff(
    db: aiosqlite.Connection, name: str, access: Access
) -> None:
    message = FakeMessage(f"/{name} moderator", reply_user=user())

    await run(HANDLERS[name], message, db, access=access)

    assert message.answers == [ru.ADMIN_ONLY]
    assert await StaffRepository(db).list(CHAT_ID) == []


async def test_plain_member_without_gate_is_denied(db: aiosqlite.Connection) -> None:
    message = FakeMessage("/staffadd moderator", sender=77, reply_user=user())

    await run(cmd_staffadd, message, db, access=None)

    assert message.answers == [ru.ADMIN_ONLY]


async def test_telegram_admin_without_gate_is_allowed(db: aiosqlite.Connection) -> None:
    message = FakeMessage("/staffadd moderator", reply_user=user())

    executor = await run(cmd_staffadd, message, db, access=None)

    assert await StaffRepository(db).get_role(CHAT_ID, USER) == MODERATOR
    assert len(executor.texts) == 1


# --- staffadd ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("word", "role"),
    [
        ("moderator", MODERATOR),
        ("модератор", MODERATOR),
        ("auditor", AUDITOR),
        ("аудитор", AUDITOR),
    ],
)
async def test_staffadd_by_reply(db: aiosqlite.Connection, word: str, role: str) -> None:
    repos = Repositories.from_connection(db)

    executor = await run(cmd_staffadd, FakeMessage(f"/staffadd {word}", reply_user=user()), db)

    member = (await StaffRepository(db).list(CHAT_ID))[0]
    assert (member.user_id, member.role, member.added_by) == (USER, role, ADMIN)
    assert executor.texts == [
        ru.STAFF_ADDED.format(
            who="@bob", role=ru.ROLE_MODERATOR if role == MODERATOR else ru.ROLE_AUDITOR
        )
    ]
    [event] = await repos.events.recent(chat_id=CHAT_ID)
    assert (event.action, event.user_id) == ("staff:added", USER)


async def test_staffadd_by_username_and_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, USER, username="Bob", full_name="Боб")

    await run(cmd_staffadd, FakeMessage("/staffadd auditor @bob"), db)
    await run(cmd_staffadd, FakeMessage("/staffadd 123456789 moderator"), db)

    roles = {m.user_id: m.role for m in await StaffRepository(db).list(CHAT_ID)}
    assert roles == {USER: AUDITOR, 123456789: MODERATOR}


async def test_staffadd_change_and_same(db: aiosqlite.Connection) -> None:
    await run(cmd_staffadd, FakeMessage("/staffadd auditor", reply_user=user()), db)

    changed = await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user()), db)
    same = await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user()), db)

    assert changed.texts == [ru.STAFF_CHANGED.format(who="@bob", role=ru.ROLE_MODERATOR)]
    assert same.texts == [ru.STAFF_SAME.format(who="@bob", role=ru.ROLE_MODERATOR)]
    assert await StaffRepository(db).get_role(CHAT_ID, USER) == MODERATOR
    actions = [e.action for e in await Repositories.from_connection(db).events.recent()]
    assert sorted(actions) == ["staff:added", "staff:changed"]


async def test_staffadd_cannot_appoint_bot(db: aiosqlite.Connection) -> None:
    by_reply = await run(
        cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user(BOT_ID)), db
    )
    by_flag = await run(
        cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user(7, is_bot=True)), db
    )
    big_bot = FakeBot()
    big_bot.id = 123456789
    by_id = await run(cmd_staffadd, FakeMessage("/staffadd moderator 123456789"), db, big_bot)

    assert by_reply.texts == by_flag.texts == by_id.texts == [ru.STAFF_IS_BOT]
    assert await StaffRepository(db).list(CHAT_ID) == []


async def test_staffadd_bad_input(db: aiosqlite.Connection) -> None:
    no_role = await run(cmd_staffadd, FakeMessage("/staffadd", reply_user=user()), db)
    bad_role = await run(cmd_staffadd, FakeMessage("/staffadd boss", reply_user=user()), db)
    no_target = await run(cmd_staffadd, FakeMessage("/staffadd moderator"), db)
    unknown = await run(cmd_staffadd, FakeMessage("/staffadd moderator @nobody"), db)

    assert no_role.texts == bad_role.texts == [ru.STAFF_ADD_USAGE]
    assert no_target.texts == [ru.MANUAL_NO_TARGET]
    assert "nobody" in unknown.texts[0]
    assert await StaffRepository(db).list(CHAT_ID) == []


# --- staff и staffdel --------------------------------------------------------


async def test_staff_list_empty_and_filled(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    empty = FakeMessage("/staff")
    await run(cmd_staff, empty, db)
    await repos.seen_users.touch(CHAT_ID, USER, username="bob", full_name="Боб")
    await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user()), db)
    await run(cmd_staffadd, FakeMessage("/staffadd auditor 123456789"), db)
    filled = FakeMessage("/staff")

    await run(cmd_staff, filled, db)

    assert empty.answers == [ru.STAFF_EMPTY]
    [text] = filled.answers
    assert f"@bob — {ru.ROLE_MODERATOR}" in text and "123456789" in text and ru.ROLE_AUDITOR in text


async def test_roles_are_per_chat(db: aiosqlite.Connection) -> None:
    await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user()), db)
    other = FakeMessage("/staff", chat_id=OTHER_CHAT)

    await run(cmd_staff, other, db)

    assert other.answers == [ru.STAFF_EMPTY]
    assert await StaffRepository(db).get_role(OTHER_CHAT, USER) is None


async def test_staffdel(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user()), db)

    removed = await run(cmd_staffdel, FakeMessage("/staffdel", reply_user=user()), db)
    again = await run(cmd_staffdel, FakeMessage("/staffdel", reply_user=user()), db)
    usage = await run(cmd_staffdel, FakeMessage("/staffdel"), db)

    assert removed.texts == [ru.STAFF_REMOVED.format(who="@bob")]
    assert again.texts == [ru.STAFF_NOT_FOUND.format(who="@bob")]
    assert usage.texts == [ru.STAFF_DEL_USAGE]
    assert await StaffRepository(db).list(CHAT_ID) == []
    actions = [e.action for e in await repos.events.recent(chat_id=CHAT_ID)]
    assert sorted(actions) == ["staff:added", "staff:remove"]


async def test_staffdel_by_id_only_in_this_chat(db: aiosqlite.Connection) -> None:
    await StaffRepository(db).set_role(OTHER_CHAT, 123456789, AUDITOR)

    result = await run(cmd_staffdel, FakeMessage("/staffdel 123456789"), db)

    mention = '<a href="tg://user?id=123456789">123456789</a>'
    assert result.texts == [ru.STAFF_NOT_FOUND.format(who=mention)]
    assert await StaffRepository(db).get_role(OTHER_CHAT, 123456789) == AUDITOR


# --- роли и права ------------------------------------------------------------


async def _access_of(db: aiosqlite.Connection, user_id: int) -> Access:
    return await resolve_access(FakeBot(), FakeMessage("/ban", sender=user_id), db)  # type: ignore[arg-type]


async def test_moderator_can_sanction_but_auditor_cannot(db: aiosqlite.Connection) -> None:
    await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user(20)), db)
    await run(cmd_staffadd, FakeMessage("/staffadd auditor", reply_user=user(30)), db)
    assert await _access_of(db, 20) is Access.MODERATOR
    assert await _access_of(db, 30) is Access.AUDITOR
    assert await _access_of(db, 40) is Access.ALL

    async def ban_as(sender: int) -> tuple[FakeMessage, FakeBot]:
        bot, message = FakeBot(), FakeMessage("/ban", sender=sender, reply_user=user(USER))
        access = await _access_of(db, sender)
        repos = Repositories.from_connection(db)
        await cmd_ban(message, CommandObject(args=None), bot, repos, None, access)  # type: ignore[arg-type]
        return message, bot

    moderator_msg, moderator_bot = await ban_as(20)
    auditor_msg, auditor_bot = await ban_as(30)

    assert moderator_bot.calls == ["ban_chat_member"]
    assert auditor_bot.calls == [] and auditor_msg.answers == [ru.ADMIN_ONLY]
    assert moderator_msg.answers != [ru.ADMIN_ONLY]


async def test_removed_staff_loses_access(db: aiosqlite.Connection) -> None:
    await run(cmd_staffadd, FakeMessage("/staffadd moderator", reply_user=user(20)), db)
    await run(cmd_staffdel, FakeMessage("/staffdel", reply_user=user(20)), db)

    assert await _access_of(db, 20) is Access.ALL


async def test_staff_role_in_other_chat_gives_no_access_here(db: aiosqlite.Connection) -> None:
    await StaffRepository(db).set_role(OTHER_CHAT, 20, MODERATOR)

    assert await _access_of(db, 20) is Access.ALL


async def test_dispatcher_staff_commands_and_gate_on_pg_store(monkeypatch) -> None:
    @asynccontextmanager
    async def transaction():
        yield

    # Реальный PgStaffStore поверх имитации asyncpg (без соединений и SQLite).
    conn = SimpleNamespace(fetchval=AsyncMock(), fetch=AsyncMock(), transaction=transaction)
    conn.fetchval.side_effect = [None, 1, AUDITOR, AUDITOR, 1, None]
    conn.fetch.return_value = [
        {"chat_id": CHAT_ID, "user_id": USER, "role": AUDITOR, "added_by": ADMIN, "created_at": 1}
    ]
    store = PgStore(conn)
    seen = SimpleNamespace(user_id=USER, username="bob", full_name="Боб")
    store.seen_users.find_by_username = AsyncMock(return_value=seen)
    store.seen_users.get = AsyncMock(return_value=seen)
    store.events.add = AsyncMock()
    settings = Settings(bot_token=f"{BOT_ID}:" + "A" * 35, allowed_chat_ids=())
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(ContextMiddleware(settings=settings, store=store))
    router = Router()
    router.message.middleware(CommandGate(ThrottleMiddleware(interval=0)))

    answers: list[str] = []
    checked: list[Access] = []

    async def answer(self: Message, text: str) -> None:
        answers.append(text)

    async def check(message: Message, access: Access, **data: Any) -> None:
        checked.append(access)
        assert data["repos"] is store
        assert "db" not in data

    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(Bot, "get_chat_member", AsyncMock(side_effect=FakeBot().get_chat_member))
    for name, handler in {**HANDLERS, "check": check}.items():
        spec = get_spec(name)
        router.message.register(handler, spec.build_filter(), flags={SPEC_FLAG: spec})
    dispatcher.include_router(router)

    updates = [
        (ADMIN, "/staffadd auditor @bob"),
        (ADMIN, "/staff"),
        (USER, "/check текст"),
        (USER, "/staff"),
        (ADMIN, "/staffdel @bob"),
        (USER, "/check текст"),
    ]
    async with Bot(settings.bot_token) as bot:
        for i, (sender, text) in enumerate(updates, 1):
            await dispatcher.feed_update(
                bot,
                Update(
                    update_id=i,
                    message=Message(
                        message_id=i,
                        date=datetime.now(timezone.utc),
                        chat=Chat(id=CHAT_ID, type="supergroup"),
                        from_user=User(id=sender, first_name="Тест", is_bot=False),
                        text=text,
                    ),
                ),
            )

    assert checked == [Access.AUDITOR]
    assert answers == [
        ru.STAFF_ADDED.format(who="@bob", role=ru.ROLE_AUDITOR),
        ru.STAFF_LIST.format(members=ru.STAFF_ENTRY.format(who="@bob", role=ru.ROLE_AUDITOR)),
        ru.ADMIN_ONLY,
        ru.STAFF_REMOVED.format(who="@bob"),
        ru.ADMIN_ONLY,
    ]
    assert [call.kwargs["action"] for call in store.events.add.await_args_list] == [
        "staff:added",
        "staff:remove",
    ]
    assert [call.args[1:] for call in conn.fetchval.await_args_list] == [
        (CHAT_ID, USER),
        (CHAT_ID, USER, AUDITOR, ADMIN, ANY),
        (CHAT_ID, USER),
        (CHAT_ID, USER),
        (CHAT_ID, USER),
        (CHAT_ID, USER),
    ]


async def test_pg_staff_lookup_failure_does_not_grant_access() -> None:
    conn = SimpleNamespace(fetchval=AsyncMock(side_effect=asyncpg.InterfaceError("pool closed")))
    bot, message = FakeBot(), FakeMessage("/check текст", sender=USER)
    assert await resolve_access(bot, message, PgStore(conn).staff) is Access.ALL
