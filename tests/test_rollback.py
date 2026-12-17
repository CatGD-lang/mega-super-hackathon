"""Откат наказаний бота (unmuteall/unbanall) на фейковом Telegram и временной БД."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import CommandObject
from aiogram.types import ChatPermissions

from app.commands import Access, get_spec
from app.db.repositories import EventRepository, PunishmentRepository, Repositories
from app.handlers.rollback import cmd_rollback, cmd_unbanall, cmd_unmuteall
from app.services.manual import DEFAULT_PERMISSIONS, ManualError
from app.services.rollback import MAX_FLOOD_WAIT, RollbackService, parse_window
from app.texts import rollback as texts
from app.texts import ru

CHAT_ID = -1001
OTHER_CHAT = -2002
MODERATOR = 1
BOT_ID = 999
NOW = 1_000_000
MINUTE = 60
HOUR = 3600
DAY = 86400

CHAT_PERMISSIONS = ChatPermissions(can_send_messages=True, can_send_polls=False)


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=None, message=text)  # type: ignore[arg-type]


def flood(seconds: int) -> TelegramRetryAfter:
    return TelegramRetryAfter(method=None, message="Too Many Requests", retry_after=seconds)  # type: ignore[arg-type]


class FakeBot:
    """Telegram-фейк: права бота, права чата и ошибки по пользователям."""

    def __init__(
        self,
        *,
        bot_status: str = "administrator",
        can_restrict: bool = True,
        permissions: ChatPermissions | None = CHAT_PERMISSIONS,
    ) -> None:
        self.id = BOT_ID
        self.bot_status = bot_status
        self.can_restrict = can_restrict
        self.permissions = permissions
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        # Ошибки по очереди: ключ — имя метода или «метод:user_id».
        self.errors: dict[str, list[Exception | None]] = {}

    def fail(self, key: str, *errors: Exception | None) -> None:
        self.errors[key] = list(errors)

    def of(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(args, kwargs) for method, args, kwargs in self.calls if method == name]

    def mutating(self) -> list[str]:
        return [m for m, _, _ in self.calls if m in ("restrict_chat_member", "unban_chat_member")]

    def _raise(self, *keys: str) -> None:
        for key in keys:
            queue = self.errors.get(key)
            if queue:
                error = queue.pop(0)
                if error is not None:
                    raise error

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        self.calls.append(("get_chat_member", (chat_id, user_id), {}))
        if user_id == self.id:
            return SimpleNamespace(status=self.bot_status, can_restrict_members=self.can_restrict)
        return SimpleNamespace(status="member")

    async def get_chat(self, chat_id: int) -> object:
        self.calls.append(("get_chat", (chat_id,), {}))
        self._raise("get_chat")
        return SimpleNamespace(permissions=self.permissions)

    async def restrict_chat_member(self, chat_id: int, user_id: int, **kwargs: Any) -> bool:
        self.calls.append(("restrict_chat_member", (chat_id, user_id), kwargs))
        self._raise("restrict_chat_member", f"restrict_chat_member:{user_id}")
        return True

    async def unban_chat_member(self, chat_id: int, user_id: int, **kwargs: Any) -> bool:
        self.calls.append(("unban_chat_member", (chat_id, user_id), kwargs))
        self._raise("unban_chat_member", f"unban_chat_member:{user_id}")
        return True


def make_repos(db: aiosqlite.Connection) -> Repositories:
    """Только репозитории отката: тест не зависит от остальных частей ``Repositories``."""
    return SimpleNamespace(  # type: ignore[return-value]
        punishments=PunishmentRepository(db), events=EventRepository(db)
    )


class Sleeper:
    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def build(
    db: aiosqlite.Connection, bot: FakeBot | None = None
) -> tuple[RollbackService, FakeBot, Repositories, Sleeper]:
    repos = make_repos(db)
    fake = bot or FakeBot()
    sleeper = Sleeper()
    service = RollbackService(fake, repos, clock=lambda: NOW, sleep=sleeper)  # type: ignore[arg-type]
    return service, fake, repos, sleeper


async def punish(
    repos: Repositories,
    user_id: int,
    kind: str,
    *,
    ago: int,
    until: int | None = None,
    source: str = "auto",
    chat_id: int = CHAT_ID,
) -> int:
    return await repos.punishments.add(
        chat_id, user_id, kind, source=source, until=until, now=NOW - ago
    )


async def revoked_at(repos: Repositories, punishment_id: int) -> int | None:
    record = await repos.punishments.get(punishment_id)
    assert record is not None
    return record.revoked_at


# --- срок --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "seconds"),
    [
        ("30m", 30 * MINUTE),
        ("2h", 2 * HOUR),
        ("1d", DAY),
        ("1w", 7 * DAY),
        ("2д 3ч", 2 * DAY + 3 * HOUR),
        ("15м", 15 * MINUTE),
        ("1н", 7 * DAY),
        ("  2h  ", 2 * HOUR),
    ],
)
def test_parse_window_uses_mute_duration_format(args: str, seconds: int) -> None:
    assert parse_window(args) == seconds


@pytest.mark.parametrize("args", [None, "", "   ", "все", "2h все", "@bob 1d", "123456789"])
def test_parse_window_without_clear_duration_is_none(args: str | None) -> None:
    assert parse_window(args) is None


def test_parse_window_bad_duration_is_explicit_error() -> None:
    with pytest.raises(ManualError) as info:
        parse_window("30")
    assert info.value.text == ru.MANUAL_BAD_DURATION.format(value="30")

    with pytest.raises(ManualError) as info:
        parse_window("400d")
    assert info.value.text == ru.MANUAL_DURATION_RANGE


# --- unmuteall ---------------------------------------------------------------


async def test_unmuteall_lifts_only_active_bot_mutes_in_window(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    recent = await punish(repos, 10, "mute", ago=30 * MINUTE, until=NOW + HOUR)
    forever = await punish(repos, 11, "mute", ago=59 * MINUTE, source="manual")
    old = await punish(repos, 12, "mute", ago=2 * HOUR, until=NOW + DAY)
    ban = await punish(repos, 13, "ban", ago=MINUTE)
    expired = await punish(repos, 14, "mute", ago=50 * MINUTE, until=NOW - MINUTE)
    revoked = await punish(repos, 15, "mute", ago=10 * MINUTE)
    await repos.punishments.revoke(revoked, now=NOW - MINUTE)
    other_chat = await punish(repos, 16, "mute", ago=MINUTE, chat_id=OTHER_CHAT)

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.ok
    assert result.lifted == (10, 11)
    assert result.text == texts.ROLLBACK_MUTE_DONE.format(period="1 ч", count=2)
    assert bot.of("get_chat") == [((CHAT_ID,), {})]  # права чата читаются один раз
    assert bot.of("restrict_chat_member") == [
        ((CHAT_ID, 10), {"permissions": CHAT_PERMISSIONS}),
        ((CHAT_ID, 11), {"permissions": CHAT_PERMISSIONS}),
    ]
    assert bot.of("unban_chat_member") == []
    assert await revoked_at(repos, recent) == NOW
    assert await revoked_at(repos, forever) == NOW
    for untouched in (old, ban, expired, other_chat):
        assert await revoked_at(repos, untouched) is None
    assert await revoked_at(repos, revoked) == NOW - MINUTE


async def test_window_boundary_is_inclusive(db: aiosqlite.Connection) -> None:
    service, _, repos, _ = build(db)
    edge = await punish(repos, 10, "mute", ago=HOUR)
    outside = await punish(repos, 11, "mute", ago=HOUR + 1)

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.lifted == (10,)
    assert await revoked_at(repos, edge) == NOW
    assert await revoked_at(repos, outside) is None


async def test_unmuteall_falls_back_to_default_permissions(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db, FakeBot(permissions=None))
    await punish(repos, 10, "mute", ago=MINUTE)

    await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert bot.of("restrict_chat_member")[0][1] == {"permissions": DEFAULT_PERMISSIONS}


async def test_repeated_mutes_of_one_user_are_one_call(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    older = await punish(repos, 10, "mute", ago=3 * HOUR, until=NOW + DAY)  # вне окна
    first = await punish(repos, 10, "mute", ago=40 * MINUTE)
    second = await punish(repos, 10, "mute", ago=5 * MINUTE, source="manual")

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.lifted == (10,)
    assert len(bot.of("restrict_chat_member")) == 1
    # Telegram снял ограничение целиком: старая запись тоже больше не действует.
    for punishment_id in (older, first, second):
        assert await revoked_at(repos, punishment_id) == NOW


# --- unbanall ----------------------------------------------------------------


async def test_unbanall_uses_only_if_banned_and_revokes(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    auto = await punish(repos, 20, "ban", ago=HOUR)
    manual = await punish(repos, 21, "ban", ago=MINUTE, until=NOW + DAY, source="manual")
    old = await punish(repos, 22, "ban", ago=2 * DAY)
    mute = await punish(repos, 23, "mute", ago=MINUTE)

    result = await service.unban_all(CHAT_ID, DAY, moderator_id=MODERATOR)

    assert result.ok
    assert result.text == texts.ROLLBACK_BAN_DONE.format(period="1 д", count=2)
    assert bot.of("unban_chat_member") == [
        ((CHAT_ID, 20), {"only_if_banned": True}),
        ((CHAT_ID, 21), {"only_if_banned": True}),
    ]
    assert bot.of("restrict_chat_member") == []
    assert bot.of("get_chat") == []
    assert await revoked_at(repos, auto) == NOW
    assert await revoked_at(repos, manual) == NOW
    assert await revoked_at(repos, old) is None
    assert await revoked_at(repos, mute) is None


async def test_kick_records_are_not_unbanned(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    kick = await punish(repos, 20, "kick", ago=MINUTE)

    result = await service.unban_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.text == texts.ROLLBACK_BAN_NONE.format(period="1 ч")
    assert bot.calls == []
    assert await revoked_at(repos, kick) is None


# --- пустой результат и журнал ---------------------------------------------------


@pytest.mark.parametrize(
    ("method", "expected"),
    [("unmute_all", texts.ROLLBACK_MUTE_NONE), ("unban_all", texts.ROLLBACK_BAN_NONE)],
)
async def test_nothing_to_roll_back_touches_nothing(
    db: aiosqlite.Connection, method: str, expected: str
) -> None:
    service, bot, repos, _ = build(db, FakeBot(bot_status="member"))

    result = await getattr(service, method)(CHAT_ID, 2 * HOUR, moderator_id=MODERATOR)

    assert result.ok
    assert result.text == expected.format(period="2 ч")
    assert result.event_id is None
    assert bot.calls == []  # ни прав бота, ни вызовов Telegram
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_rollback_is_written_to_the_journal(db: aiosqlite.Connection) -> None:
    service, _, repos, _ = build(db)
    await punish(repos, 20, "ban", ago=MINUTE)

    result = await service.unban_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.event_id is not None
    event = await repos.events.get(result.event_id)
    assert event is not None
    assert (event.chat_id, event.action, event.verdict, event.created_at) == (
        CHAT_ID,
        "manual:unbanall",
        "allow",
        NOW,
    )
    finding = event.findings[0]
    assert finding["moderator_id"] == MODERATOR
    assert (finding["window"], finding["lifted"], finding["failed"]) == (HOUR, 1, 0)
    assert finding["lifted_ids"] == [20]


async def test_anonymous_admin_is_logged_as_none(db: aiosqlite.Connection) -> None:
    service, _, repos, _ = build(db)
    await punish(repos, 10, "mute", ago=MINUTE)

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=None)

    event = await repos.events.get(result.event_id)  # type: ignore[arg-type]
    assert event is not None and event.findings[0]["moderator_id"] is None


# --- ошибки Telegram ----------------------------------------------------------


async def test_error_on_one_user_does_not_stop_the_rest(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    first = await punish(repos, 20, "ban", ago=3 * MINUTE)
    broken = await punish(repos, 21, "ban", ago=2 * MINUTE)
    last = await punish(repos, 22, "ban", ago=MINUTE)
    bot.fail("unban_chat_member:21", bad_request("Bad Request: user not found"))

    result = await service.unban_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert not result.ok
    assert (result.lifted, result.failed) == ((20, 22), (21,))
    assert [args[1] for args, _ in bot.of("unban_chat_member")] == [20, 21, 22]
    assert await revoked_at(repos, first) == NOW
    assert await revoked_at(repos, broken) is None  # повтор команды попробует снова
    assert await revoked_at(repos, last) == NOW
    assert result.text == texts.ROLLBACK_BAN_DONE.format(
        period="1 ч", count=2
    ) + texts.ROLLBACK_FAILED.format(count=1, error=ru.MANUAL_TG_NOT_FOUND)
    event = await repos.events.get(result.event_id)  # type: ignore[arg-type]
    assert event is not None
    assert (event.findings[0]["lifted"], event.findings[0]["failed_ids"]) == (2, [21])


async def test_repeat_after_failure_retries_only_the_failed(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    await punish(repos, 10, "mute", ago=2 * MINUTE)
    await punish(repos, 11, "mute", ago=MINUTE)
    bot.fail("restrict_chat_member:11", bad_request("Bad Request: not enough rights"))
    await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)
    bot.calls.clear()

    again = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert again.ok
    assert again.lifted == (11,)
    assert [args[1] for args, _ in bot.of("restrict_chat_member")] == [11]


async def test_all_failed_reports_zero_and_keeps_records(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    record = await punish(repos, 10, "mute", ago=MINUTE)
    bot.fail("restrict_chat_member", bad_request("Bad Request: <boom>"))

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert not result.ok
    assert result.text.startswith(texts.ROLLBACK_MUTE_DONE.format(period="1 ч", count=0))
    assert ru.MANUAL_TG_ERROR in result.text and "boom" not in result.text
    assert await revoked_at(repos, record) is None


async def test_bot_without_rights_does_nothing(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db, FakeBot(can_restrict=False))
    record = await punish(repos, 20, "ban", ago=MINUTE)

    result = await service.unban_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert (result.ok, result.text) == (
        False,
        ru.MANUAL_BOT_NO_RIGHT.format(rights=ru.MANUAL_RIGHT_RESTRICT),
    )
    assert bot.mutating() == []
    assert await revoked_at(repos, record) is None
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_bot_not_admin_does_nothing(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db, FakeBot(bot_status="member"))
    await punish(repos, 10, "mute", ago=MINUTE)

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.text == ru.MANUAL_BOT_NOT_ADMIN.format(rights=ru.MANUAL_RIGHT_RESTRICT)
    assert bot.mutating() == []


async def test_get_chat_failure_aborts_unmuteall(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    record = await punish(repos, 10, "mute", ago=MINUTE)
    bot.fail("get_chat", bad_request("Bad Request: chat not found"))

    result = await service.unmute_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert not result.ok
    assert bot.mutating() == []
    assert await revoked_at(repos, record) is None


async def test_short_flood_wait_is_waited_and_retried(db: aiosqlite.Connection) -> None:
    service, bot, repos, sleeper = build(db)
    record = await punish(repos, 20, "ban", ago=MINUTE)
    bot.fail("unban_chat_member:20", flood(3))

    result = await service.unban_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.ok and result.lifted == (20,)
    assert sleeper.waits == [3]
    assert len(bot.of("unban_chat_member")) == 2
    assert await revoked_at(repos, record) == NOW


async def test_long_flood_wait_stops_and_leaves_the_rest(db: aiosqlite.Connection) -> None:
    service, bot, repos, sleeper = build(db)
    await punish(repos, 20, "ban", ago=3 * MINUTE)
    await punish(repos, 21, "ban", ago=2 * MINUTE)
    rest = await punish(repos, 22, "ban", ago=MINUTE)
    bot.fail("unban_chat_member:21", flood(MAX_FLOOD_WAIT + 1))

    result = await service.unban_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert (result.lifted, result.failed) == ((20,), (21, 22))
    assert sleeper.waits == []
    assert [args[1] for args, _ in bot.of("unban_chat_member")] == [20, 21]
    assert texts.ROLLBACK_FLOOD.format(seconds=MAX_FLOOD_WAIT + 1) in result.text
    assert await revoked_at(repos, rest) is None


# --- rollback_all (команда /rollback) ----------------------------------------


async def test_rollback_all_lifts_mutes_and_bans_in_one_call(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)
    mute = await punish(repos, 10, "mute", ago=2 * MINUTE)
    ban = await punish(repos, 20, "ban", ago=MINUTE)

    result = await service.rollback_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.ok
    assert result.lifted == (10, 20)
    assert texts.ROLLBACK_MUTE_DONE.format(period="1 ч", count=1) in result.text
    assert texts.ROLLBACK_BAN_DONE.format(period="1 ч", count=1) in result.text
    assert texts.ROLLBACK_NONE.format(period="1 ч") not in result.text
    assert [args[1] for args, _ in bot.of("restrict_chat_member")] == [10]
    assert [args[1] for args, _ in bot.of("unban_chat_member")] == [20]
    assert await revoked_at(repos, mute) == NOW
    assert await revoked_at(repos, ban) == NOW
    actions = [event.action for event in await repos.events.recent(chat_id=CHAT_ID)]
    assert actions == ["manual:unbanall", "manual:unmuteall"]
    assert result.event_id == max(event.id for event in await repos.events.recent(chat_id=CHAT_ID))


async def test_rollback_all_with_nothing_reports_nothing(db: aiosqlite.Connection) -> None:
    service, bot, repos, _ = build(db)

    result = await service.rollback_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert result.ok
    assert result.lifted == result.failed == ()
    assert result.text == texts.ROLLBACK_NONE.format(period="1 ч")
    assert bot.mutating() == []
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_rollback_all_reports_rights_error_instead_of_nothing(
    db: aiosqlite.Connection,
) -> None:
    """Если бот не может снимать, это ошибка, а не «снимать нечего»."""
    service, bot, repos, _ = build(db, FakeBot(bot_status="member"))
    await punish(repos, 10, "mute", ago=MINUTE)

    result = await service.rollback_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert not result.ok
    assert result.text == ru.MANUAL_BOT_NOT_ADMIN.format(rights=ru.MANUAL_RIGHT_RESTRICT)
    assert bot.mutating() == []


async def test_rollback_all_keeps_a_failed_kind_and_lifts_the_other(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos, _ = build(db)
    mute = await punish(repos, 10, "mute", ago=MINUTE)
    ban = await punish(repos, 20, "ban", ago=MINUTE)
    bot.fail("unban_chat_member:20", bad_request("Bad Request: user not found"))

    result = await service.rollback_all(CHAT_ID, HOUR, moderator_id=MODERATOR)

    assert not result.ok
    assert (result.lifted, result.failed) == ((10,), (20,))
    assert await revoked_at(repos, mute) == NOW
    assert await revoked_at(repos, ban) is None
    assert texts.ROLLBACK_MUTE_DONE.format(period="1 ч", count=1) in result.text
    assert texts.ROLLBACK_FAILED.format(count=1, error="") not in result.text
    assert "Не удалось снять ограничения. Участников: 1." in result.text


# --- хендлеры -----------------------------------------------------------------


class FakeMessage:
    def __init__(self, text: str, *, chat_type: str = "supergroup") -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Чат")
        self.from_user = SimpleNamespace(id=MODERATOR)
        self.sender_chat = None
        self.text = text
        self.answers: list[str] = []

    @property
    def args(self) -> str | None:
        parts = self.text.split(maxsplit=1)
        return parts[1] if len(parts) > 1 else None

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


HANDLERS = {
    "unmuteall": cmd_unmuteall,
    "unbanall": cmd_unbanall,
    "rollback": cmd_rollback,
}


async def call(
    name: str,
    text: str,
    db: aiosqlite.Connection,
    *,
    access: Access | None = Access.ADMIN,
    chat_type: str = "supergroup",
) -> tuple[FakeMessage, FakeBot, Repositories]:
    repos = make_repos(db)
    bot = FakeBot()
    message = FakeMessage(text, chat_type=chat_type)
    command = CommandObject(args=message.args)
    await HANDLERS[name](message, command, bot, repos, None, access)  # type: ignore[arg-type]
    return message, bot, repos


@pytest.mark.parametrize("name", HANDLERS)
def test_commands_are_implemented_admin_group_commands(name: str) -> None:
    spec = get_spec(name)

    assert spec.implemented
    assert spec.access is Access.ADMIN
    assert spec.scope.value == "group"
    assert spec.args == "<срок>"
    assert parse_window(spec.example.split(maxsplit=1)[1]) is not None


@pytest.mark.parametrize("name", HANDLERS)
@pytest.mark.parametrize("access", [Access.ALL, Access.AUDITOR, Access.MODERATOR])
async def test_below_registry_level_is_denied(
    db: aiosqlite.Connection, name: str, access: Access
) -> None:
    repos = make_repos(db)
    await punish(repos, 10, "mute", ago=MINUTE)
    await punish(repos, 20, "ban", ago=MINUTE)

    message, bot, repos = await call(name, f"/{name} 1h", db, access=access)

    assert message.answers == [ru.ADMIN_ONLY]
    assert bot.calls == []
    assert await repos.events.recent(chat_id=CHAT_ID) == []


@pytest.mark.parametrize("name", HANDLERS)
async def test_private_chat_is_refused(db: aiosqlite.Connection, name: str) -> None:
    message, bot, _ = await call(name, f"/{name} 1h", db, chat_type="private")

    assert message.answers == [ru.GROUP_ONLY]
    assert bot.calls == []


@pytest.mark.parametrize(
    ("name", "usage"),
    [
        ("unmuteall", texts.ROLLBACK_MUTE_USAGE),
        ("unbanall", texts.ROLLBACK_BAN_USAGE),
        ("rollback", texts.ROLLBACK_USAGE),
    ],
)
@pytest.mark.parametrize("args", ["", " всех", " 2h всех"])
async def test_without_duration_shows_usage(
    db: aiosqlite.Connection, name: str, usage: str, args: str
) -> None:
    repos = make_repos(db)
    await punish(repos, 10, "mute", ago=MINUTE)
    await punish(repos, 20, "ban", ago=MINUTE)

    message, bot, _ = await call(name, f"!{name}{args}", db)

    assert message.answers == [usage]
    assert "<code>" in usage
    assert bot.calls == []


async def test_bad_duration_is_explained(db: aiosqlite.Connection) -> None:
    message, bot, _ = await call("unbanall", "!разбанвсех 30", db)

    assert message.answers == [ru.MANUAL_BAD_DURATION.format(value="30")]
    assert bot.calls == []


async def test_handler_rolls_back_and_reports_count(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    real = int(__import__("time").time())
    await repos.punishments.add(CHAT_ID, 10, "mute", source="auto", now=real - 10 * MINUTE)
    await repos.punishments.add(CHAT_ID, 11, "mute", source="manual", now=real - 2 * DAY)

    message, bot, repos = await call("unmuteall", "!размутвсех 1ч", db)

    assert message.answers == [texts.ROLLBACK_MUTE_DONE.format(period="1 ч", count=1)]
    assert [args[1] for args, _ in bot.of("restrict_chat_member")] == [10]
    [event] = await repos.events.recent(chat_id=CHAT_ID)
    assert event.action == "manual:unmuteall"
    assert event.findings[0]["moderator_id"] == MODERATOR


async def test_rollback_handler_lifts_mutes_and_bans(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    real = int(__import__("time").time())
    await repos.punishments.add(CHAT_ID, 10, "mute", source="auto", now=real - 10 * MINUTE)
    await repos.punishments.add(CHAT_ID, 20, "ban", source="auto", now=real - 5 * MINUTE)

    message, bot, repos = await call("rollback", "!откат 1ч", db)

    [answer] = message.answers
    assert texts.ROLLBACK_MUTE_DONE.format(period="1 ч", count=1) in answer
    assert texts.ROLLBACK_BAN_DONE.format(period="1 ч", count=1) in answer
    assert [args[1] for args, _ in bot.of("restrict_chat_member")] == [10]
    assert [args[1] for args, _ in bot.of("unban_chat_member")] == [20]
    actions = {event.action for event in await repos.events.recent(chat_id=CHAT_ID)}
    assert actions == {"manual:unmuteall", "manual:unbanall"}
