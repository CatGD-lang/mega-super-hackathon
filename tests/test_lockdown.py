"""Закрытие чата и режим атаки: права чата, сроки, кик новичков, миграция."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.filters import CommandObject
from aiogram.types import ChatPermissions

from app.commands import Access, get_spec
from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.handlers.lockdown import cmd_kickall, cmd_kickalloff, cmd_ro, cmd_rooff
from app.services.lockdown import (
    DEFAULT_PERMISSIONS,
    LOCKED_PERMISSIONS,
    RAID,
    RO,
    LockdownRepository,
    LockdownService,
)
from app.texts import lockdown as texts
from app.texts import ru

CHAT_ID = -1001
ADMIN = 1
NEWBIE = 5
BOT_ID = 999
ORIGINAL = ChatPermissions(
    can_send_messages=True, can_send_photos=False, can_send_polls=False, can_invite_users=True
)


class Clock:
    def __init__(self, now: float = 1_000_000) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeBot:
    def __init__(self, permissions: ChatPermissions | None = ORIGINAL) -> None:
        self.id = BOT_ID
        self.permissions = permissions
        self.statuses: dict[int, str] = {ADMIN: "administrator"}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.sent: list[str] = []

    def of(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(a, k) for method, a, k in self.calls if method == name]

    async def get_chat(self, chat_id: int) -> object:
        return SimpleNamespace(id=chat_id, permissions=self.permissions)

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        return SimpleNamespace(status=self.statuses.get(user_id, "member"))

    async def set_chat_permissions(self, chat_id: int, permissions: Any, **kw: Any) -> bool:
        self.calls.append(("set_chat_permissions", (chat_id, permissions), kw))
        self.permissions = permissions
        return True

    async def ban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("ban_chat_member", args, kwargs))
        return True

    async def unban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        self.calls.append(("unban_chat_member", args, kwargs))
        return True

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> object:
        self.sent.append(text)
        return SimpleNamespace(message_id=1)


class FakeMessage:
    def __init__(self, text: str) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type="supergroup", title="Чат")
        self.from_user = SimpleNamespace(id=ADMIN)
        self.sender_chat = None
        self.text = text
        self.answers: list[str] = []

    @property
    def args(self) -> str | None:
        parts = self.text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else None

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


def newbie(user_id: int = NEWBIE) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, full_name="Новичок", is_bot=False)


# --- реестр ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "access"),
    [("ro", Access.MODERATOR), ("rooff", Access.MODERATOR)]
    + [("kickall", Access.ADMIN), ("kickalloff", Access.ADMIN)],
)
def test_commands_are_implemented_with_registry_rights(name: str, access: Access) -> None:
    spec = get_spec(name)
    assert spec.implemented
    assert spec.access is access
    assert spec.handler is not None


# --- /ro и /rooff ------------------------------------------------------------


async def test_ro_saves_permissions_and_rooff_restores_them_exactly(
    db: aiosqlite.Connection,
) -> None:
    bot = FakeBot()
    service = LockdownService(bot, db, clock=Clock())

    text = await service.close_chat(CHAT_ID, moderator_id=ADMIN)

    assert text == texts.RO_ON
    assert bot.permissions == LOCKED_PERMISSIONS
    state = await LockdownRepository(db).get(CHAT_ID, RO)
    assert state is not None and state.permissions_json

    text = await service.open_chat(CHAT_ID, moderator_id=ADMIN)

    assert text == texts.RO_OFF
    assert bot.permissions == ORIGINAL
    assert bot.of("set_chat_permissions")[-1][1] == {"use_independent_chat_permissions": True}
    assert await LockdownRepository(db).get(CHAT_ID, RO) is None


async def test_repeated_ro_does_not_overwrite_saved_permissions(db: aiosqlite.Connection) -> None:
    bot = FakeBot()
    service = LockdownService(bot, db, clock=Clock())
    await service.close_chat(CHAT_ID, moderator_id=ADMIN)

    assert await service.close_chat(CHAT_ID, moderator_id=ADMIN) == texts.RO_ALREADY
    await service.open_chat(CHAT_ID, moderator_id=ADMIN)

    assert bot.permissions == ORIGINAL


async def test_rooff_without_saved_state_sets_defaults(db: aiosqlite.Connection) -> None:
    """Перезапуск/потеря БД: чат не остаётся закрытым навсегда."""
    bot = FakeBot(permissions=LOCKED_PERMISSIONS)

    text = await LockdownService(bot, db).open_chat(CHAT_ID, moderator_id=ADMIN)

    assert text == texts.RO_OFF_DEFAULT
    assert bot.permissions == DEFAULT_PERMISSIONS


async def test_rooff_with_corrupt_saved_permissions_reports_defaults(
    db: aiosqlite.Connection,
) -> None:
    bot = FakeBot(permissions=LOCKED_PERMISSIONS)
    repo = LockdownRepository(db)
    await repo.put(CHAT_ID, RO, until=None, now=1, permissions_json="{")

    text = await LockdownService(bot, db).open_chat(CHAT_ID, moderator_id=ADMIN)

    assert text == texts.RO_OFF_DEFAULT
    assert bot.permissions == DEFAULT_PERMISSIONS
    assert await repo.get(CHAT_ID, RO) is None


async def test_ro_state_survives_restart_and_expires_at_startup(
    db: aiosqlite.Connection,
) -> None:
    clock = Clock()
    bot = FakeBot()
    await LockdownService(bot, db, clock=clock).close_chat(
        CHAT_ID, moderator_id=ADMIN, duration=1800
    )
    clock.now += 1801

    # «Новый процесс»: новый сервис, состояние только в БД.
    expired = await LockdownService(FakeBot(LOCKED_PERMISSIONS), db, clock=clock).expire_due()

    assert expired == [(CHAT_ID, texts.RO_EXPIRED)]
    assert await LockdownRepository(db).get(CHAT_ID, RO) is None


async def test_ro_handler_denies_below_moderator(db: aiosqlite.Connection) -> None:
    bot = FakeBot()
    message = FakeMessage("/ro")

    await cmd_ro(message, CommandObject(args=None), bot, db, None, Access.AUDITOR)

    assert message.answers == [ru.ADMIN_ONLY]
    assert bot.calls == []


async def test_ro_and_rooff_handlers(db: aiosqlite.Connection) -> None:
    bot = FakeBot()

    await cmd_ro(FakeMessage("!тишина 30м"), CommandObject(args="30м"), bot, db, None, Access.ADMIN)
    assert bot.permissions == LOCKED_PERMISSIONS
    state = await LockdownRepository(db).get(CHAT_ID, RO)
    assert state is not None and state.until is not None

    await cmd_rooff(FakeMessage("!тишинаоткл"), bot, db, None, Access.ADMIN)
    assert bot.permissions == ORIGINAL
    assert bot.sent[-1] == texts.RO_OFF


async def test_ro_bad_duration_changes_nothing(db: aiosqlite.Connection) -> None:
    bot = FakeBot()

    await cmd_ro(FakeMessage("/ro abc"), CommandObject(args="abc"), bot, db, None, Access.ADMIN)

    assert bot.calls == []
    assert bot.sent and bot.sent[0].startswith("Укажите срок от 1 минуты до 366 дней")


# --- /kickall и /kickalloff --------------------------------------------------


async def test_raid_kicks_newbie_and_counts(db: aiosqlite.Connection) -> None:
    bot = FakeBot()
    service = LockdownService(bot, db, clock=Clock())
    await service.start_raid(CHAT_ID, moderator_id=ADMIN)

    result = await service.on_join(CHAT_ID, newbie(), added_by=NEWBIE, new_status="member")

    assert result.kicked
    assert bot.of("ban_chat_member") == [((CHAT_ID, NEWBIE), {})]
    assert bot.of("unban_chat_member") == [((CHAT_ID, NEWBIE), {"only_if_banned": True})]
    assert "Всего исключено: 1" in (result.text or "")
    assert await service.stop_raid(CHAT_ID, moderator_id=ADMIN) == texts.RAID_OFF.format(kicked=1)


async def test_raid_spares_admins_admin_bots_and_users_added_by_admin(
    db: aiosqlite.Connection,
) -> None:
    bot = FakeBot()
    bot.statuses[7] = "administrator"
    service = LockdownService(bot, db, clock=Clock())
    await service.start_raid(CHAT_ID, moderator_id=ADMIN)

    admin_join = await service.on_join(CHAT_ID, newbie(7), added_by=7)
    admin_bot = await service.on_join(
        CHAT_ID, newbie(8), added_by=ADMIN, new_status="administrator"
    )
    added_by_admin = await service.on_join(CHAT_ID, newbie(9), added_by=ADMIN, new_status="member")

    assert not admin_join.kicked and not admin_bot.kicked and not added_by_admin.kicked
    assert bot.of("ban_chat_member") == []


async def test_no_raid_no_kick(db: aiosqlite.Connection) -> None:
    bot = FakeBot()

    result = await LockdownService(bot, db).on_join(CHAT_ID, newbie(), added_by=NEWBIE)

    assert not result.kicked
    assert bot.calls == []


async def test_raid_switches_off_by_itself_after_deadline(db: aiosqlite.Connection) -> None:
    clock = Clock()
    bot = FakeBot()
    service = LockdownService(bot, db, clock=clock)
    await service.start_raid(CHAT_ID, moderator_id=ADMIN)  # по умолчанию час
    clock.now += 3601

    result = await service.on_join(CHAT_ID, newbie(), added_by=NEWBIE)

    assert not result.kicked
    assert result.expired_text == texts.RAID_EXPIRED.format(kicked=0)
    assert bot.of("ban_chat_member") == []
    assert await LockdownRepository(db).get(CHAT_ID, RAID) is None


async def test_raid_expires_at_startup(db: aiosqlite.Connection) -> None:
    clock = Clock()
    service = LockdownService(FakeBot(), db, clock=clock)
    await service.start_raid(CHAT_ID, moderator_id=ADMIN, duration=900)
    clock.now += 901

    assert await service.expire_due() == [(CHAT_ID, texts.RAID_EXPIRED.format(kicked=0))]


async def test_kickall_handlers_with_duration_and_rights(db: aiosqlite.Connection) -> None:
    bot = FakeBot()
    denied = FakeMessage("!рейд")
    await cmd_kickall(denied, CommandObject(args=None), bot, db, None, Access.MODERATOR)
    assert denied.answers == [ru.ADMIN_ONLY]
    assert await LockdownRepository(db).get(CHAT_ID, RAID) is None

    await cmd_kickall(
        FakeMessage("!рейд 15м"), CommandObject(args="15м"), bot, db, None, Access.ADMIN
    )
    state = await LockdownRepository(db).get(CHAT_ID, RAID)
    assert state is not None and state.until is not None
    assert state.until - state.created_at == 900

    await cmd_kickalloff(FakeMessage("!рейдстоп"), bot, db, None, Access.ADMIN)
    assert bot.sent[-1] == texts.RAID_OFF.format(kicked=0)
    assert await LockdownRepository(db).get(CHAT_ID, RAID) is None


# --- миграция ----------------------------------------------------------------


async def test_migration_is_idempotent_on_old_db(tmp_path: Any) -> None:
    conn = await connect(tmp_path / "old.db")
    try:
        # Старая БД: таблица уже есть, а записи о миграции 007 нет.
        await conn.executescript((MIGRATIONS_DIR / "007_lockdown.sql").read_text("utf-8"))
        applied = await init_db(conn)
        assert "007_lockdown" in applied
        assert await init_db(conn) == []
        await LockdownRepository(conn).put(CHAT_ID, RAID, until=10, now=1)
        assert (await LockdownRepository(conn).get(CHAT_ID, RAID)) is not None
    finally:
        await conn.close()


# --- роутер вступлений и старт -------------------------------------------------


def test_build_router_registers_join_and_startup() -> None:
    from app.handlers.lockdown import build_router

    router = build_router()

    assert len(router.chat_member.handlers) == 1
    assert len(router.startup.handlers) == 1


async def test_join_event_handler_kicks_in_raid(db: aiosqlite.Connection) -> None:
    from app.handlers.lockdown import on_member_joined

    bot = FakeBot()
    await LockdownService(bot, db).start_raid(CHAT_ID, moderator_id=ADMIN)
    event = SimpleNamespace(
        chat=SimpleNamespace(id=CHAT_ID),
        from_user=SimpleNamespace(id=NEWBIE),
        new_chat_member=SimpleNamespace(user=newbie(), status="member"),
    )

    await on_member_joined(event, bot, db)  # type: ignore[arg-type]

    assert bot.of("ban_chat_member") == [((CHAT_ID, NEWBIE), {})]
    assert bot.sent and "Всего исключено: 1" in bot.sent[0]


async def test_startup_hook_expires_due_modes(db: aiosqlite.Connection) -> None:
    from app.handlers.lockdown import on_startup

    await LockdownService(FakeBot(), db, clock=Clock(1)).start_raid(
        CHAT_ID, moderator_id=ADMIN, duration=60
    )
    dispatcher = SimpleNamespace(
        update=SimpleNamespace(outer_middleware=[SimpleNamespace(conn=db)])
    )
    bot = FakeBot()

    await on_startup(bot, dispatcher)  # type: ignore[arg-type]

    assert await LockdownRepository(db).get(CHAT_ID, RAID) is None
    assert bot.sent == [texts.RAID_EXPIRED.format(kicked=0)]
