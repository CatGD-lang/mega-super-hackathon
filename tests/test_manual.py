"""Ручная модерация: разбор аргументов, поиск цели и санкции на фейковом Telegram."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.types import ChatPermissions

from app.db.repositories import Repositories
from app.services.manual import (
    DEFAULT_PERMISSIONS,
    ManualError,
    ManualService,
    ParsedArgs,
    Target,
    TargetRef,
    message_args,
    parse_args,
    resolve_target,
    telegram_error_text,
)
from app.services.strikes import Punishment
from app.services.telegram_executor import MUTE_PERMISSIONS
from app.texts import ru

CHAT_ID = -1001
MODERATOR = 1
BOT_ID = 999
USER = 5
NOW = 1_000_000
HOUR = 3600
DAY = 86400

CHAT_PERMISSIONS = ChatPermissions(can_send_messages=True, can_send_polls=False)


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=None, message=text)  # type: ignore[arg-type]


def forbidden(text: str) -> TelegramForbiddenError:
    return TelegramForbiddenError(method=None, message=text)  # type: ignore[arg-type]


class FakeBot:
    """Telegram-фейк: роли участников, права бота и заранее заданные ошибки."""

    def __init__(
        self,
        *,
        bot_status: str = "administrator",
        can_restrict: bool = True,
        can_delete: bool = True,
        permissions: ChatPermissions | None = CHAT_PERMISSIONS,
    ) -> None:
        self.id = BOT_ID
        self.statuses: dict[int, str] = {}
        self.bot_status = bot_status
        self.can_restrict = can_restrict
        self.can_delete = can_delete
        self.permissions = permissions
        self.errors: dict[str, list[Exception | None]] = {}
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def fail(self, key: str, *errors: Exception | None) -> None:
        """Ошибки по очереди на вызовы ``key`` (``None`` — этот вызов проходит)."""
        self.errors[key] = list(errors)

    def of(self, name: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
        return [(args, kwargs) for method, args, kwargs in self.calls if method == name]

    def names(self) -> list[str]:
        return [method for method, _, _ in self.calls if method != "get_chat_member"]

    async def _call(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.calls.append((name, args, kwargs))
        queue = self.errors.get(name)
        if queue:
            error = queue.pop(0)
            if error is not None:
                raise error

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        key = f"get_chat_member:{user_id}"
        await self._call("get_chat_member", (chat_id, user_id), {})
        queue = self.errors.get(key)
        if queue:
            error = queue.pop(0)
            if error is not None:
                raise error
        if user_id == self.id:
            return SimpleNamespace(
                status=self.bot_status,
                can_restrict_members=self.can_restrict,
                can_delete_messages=self.can_delete,
            )
        return SimpleNamespace(status=self.statuses.get(user_id, "member"))

    async def restrict_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        await self._call("restrict_chat_member", args, kwargs)
        return True

    async def ban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        await self._call("ban_chat_member", args, kwargs)
        return True

    async def unban_chat_member(self, *args: Any, **kwargs: Any) -> bool:
        await self._call("unban_chat_member", args, kwargs)
        return True

    async def delete_message(self, *args: Any, **kwargs: Any) -> bool:
        await self._call("delete_message", args, kwargs)
        return True

    async def get_chat(self, chat_id: int) -> object:
        await self._call("get_chat", (chat_id,), {})
        return SimpleNamespace(permissions=self.permissions)


def build(
    db: aiosqlite.Connection,
    bot: FakeBot | None = None,
    **kwargs: Any,
) -> tuple[ManualService, FakeBot, Repositories]:
    repos = Repositories.from_connection(db)
    fake = bot or FakeBot()
    service = ManualService(fake, repos, clock=lambda: NOW, **kwargs)  # type: ignore[arg-type]
    return service, fake, repos


async def punishments(repos: Repositories, user_id: int = USER) -> list[Any]:
    return await repos.punishments.list_for_user(CHAT_ID, user_id)


# --- parse_args --------------------------------------------------------------


def parse(args: str, *, duration: bool = True, target: bool = True) -> ParsedArgs:
    return parse_args(args, allow_duration=duration, allow_target=target)


def test_parse_empty() -> None:
    assert parse("") == ParsedArgs()
    assert parse("   ") == ParsedArgs()


@pytest.mark.parametrize(
    ("args", "seconds"),
    [
        ("30m", 1800),
        ("2h", 2 * HOUR),
        ("1d", DAY),
        ("1w", 7 * DAY),
        ("2d 3h", 2 * DAY + 3 * HOUR),
        ("2д 3ч", 2 * DAY + 3 * HOUR),
        ("2d3h", 2 * DAY + 3 * HOUR),
        ("2д3ч", 2 * DAY + 3 * HOUR),
        ("15м", 900),
        ("1н", 7 * DAY),
    ],
)
def test_parse_duration_forms(args: str, seconds: int) -> None:
    assert parse(args).duration == seconds


def test_parse_without_duration_is_permanent() -> None:
    assert parse("@bob спам").duration is None
    assert parse("спам").duration is None


def test_parse_duration_target_reason_in_any_order() -> None:
    first = parse("2h @bob флуд и спам")
    second = parse("@bob 2h флуд и спам")

    assert first == second
    assert first.duration == 2 * HOUR
    assert first.ref == TargetRef(username="bob")
    assert first.reason == "флуд и спам"


def test_parse_numeric_id_target() -> None:
    parsed = parse("123456789 1d")

    assert parsed.ref == TargetRef(user_id=123456789)
    assert parsed.duration == DAY


def test_parse_short_number_is_a_forgotten_unit_not_an_id() -> None:
    with pytest.raises(ManualError) as info:
        parse("30")
    assert "30" in info.value.text
    assert info.value.text == ru.MANUAL_BAD_DURATION.format(value="30")


@pytest.mark.parametrize("args", ["0m", "400d", "367d", "53w"])
def test_parse_out_of_range_is_explicit_error(args: str) -> None:
    with pytest.raises(ManualError) as info:
        parse(args)
    assert info.value.text == ru.MANUAL_DURATION_RANGE


@pytest.mark.parametrize("args", ["2h 3x", "5z", "1d 1d", "2h2h"])
def test_parse_unknown_unit_or_repeat_is_bad_duration(args: str) -> None:
    with pytest.raises(ManualError) as info:
        parse(args)
    assert info.value.text.startswith("Не удалось прочитать срок")


def test_parse_reason_keeps_later_duration_like_words() -> None:
    parsed = parse("спам 2h")

    assert parsed.duration is None
    assert parsed.reason == "спам 2h"


def test_parse_reply_form_does_not_take_target_from_text() -> None:
    parsed = parse("2h @bob спам", target=False)

    assert parsed.ref is None
    assert parsed.duration == 2 * HOUR
    assert parsed.reason == "@bob спам"


def test_parse_without_duration_keeps_digits_in_reason() -> None:
    parsed = parse("30 минут назад писал", duration=False, target=False)

    assert parsed.duration is None
    assert parsed.reason == "30 минут назад писал"


def test_parse_second_mention_goes_to_reason() -> None:
    parsed = parse("@bob @alice")

    assert parsed.ref == TargetRef(username="bob")
    assert parsed.reason == "@alice"


def test_parse_lone_at_sign_is_reason() -> None:
    parsed = parse("@ мусор")

    assert parsed.ref is None
    assert parsed.reason == "@ мусор"


def test_parse_reason_is_truncated() -> None:
    assert len(parse("а" * 500).reason) == 200


# --- message_args ------------------------------------------------------------


def entity(offset: int, length: int, user: object | None, kind: str = "text_mention") -> object:
    return SimpleNamespace(type=kind, offset=offset, length=length, user=user)


def test_message_args_without_mention_returns_command_args() -> None:
    message = SimpleNamespace(text="/mute @bob 2h", entities=None)

    assert message_args(message, "  @bob 2h ") == ("@bob 2h", None)
    assert message_args(message, None) == ("", None)


def test_message_args_text_mention_cuts_multiword_name() -> None:
    user = SimpleNamespace(id=77, username=None, full_name="Вася Пупкин", first_name="Вася")
    message = SimpleNamespace(text="!mute Вася Пупкин 2h спам", entities=[entity(6, 11, user)])

    args, ref = message_args(message, "Вася Пупкин 2h спам")

    assert args == "2h спам"
    assert ref == TargetRef(user_id=77, username=None, full_name="Вася Пупкин")


def test_message_args_offsets_are_utf16() -> None:
    user = SimpleNamespace(id=78, username="x", full_name="😀 Вася")
    # Эмодзи занимает две единицы UTF-16: имя длиной 7, а не 6.
    message = SimpleNamespace(text="/mute 😀 Вася 1h", entities=[entity(6, 7, user)])

    args, ref = message_args(message, "😀 Вася 1h")

    assert args == "1h"
    assert ref is not None
    assert ref.user_id == 78


def test_message_args_ignores_mentions_without_user_and_other_entities() -> None:
    message = SimpleNamespace(
        text="/mute @bob 1h",
        entities=[entity(6, 4, None), entity(6, 4, SimpleNamespace(id=1), kind="mention")],
    )

    assert message_args(message, "@bob 1h") == ("@bob 1h", None)


# --- resolve_target ----------------------------------------------------------


def make_message(**extra: Any) -> SimpleNamespace:
    base: dict[str, Any] = {"chat": SimpleNamespace(id=CHAT_ID), "reply_to_message": None}
    base.update(extra)
    return SimpleNamespace(**base)


async def test_target_from_reply_wins_over_reference(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    reply = SimpleNamespace(
        from_user=SimpleNamespace(id=USER, username="bob", full_name="Боб"),
        forum_topic_created=None,
    )

    target = await resolve_target(
        make_message(reply_to_message=reply), TargetRef(user_id=123456), repos.seen_users
    )

    assert target == Target(USER, "bob", "Боб")


async def test_forum_topic_service_reply_is_not_a_target(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    reply = SimpleNamespace(
        from_user=SimpleNamespace(id=USER, username="bob"), forum_topic_created=object()
    )

    with pytest.raises(ManualError) as info:
        await resolve_target(make_message(reply_to_message=reply), None, repos.seen_users)
    assert info.value.text == ru.MANUAL_NO_TARGET

    target = await resolve_target(
        make_message(reply_to_message=reply), TargetRef(user_id=123456), repos.seen_users
    )
    assert target.user_id == 123456


async def test_reply_without_author_falls_back_to_reference(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    reply = SimpleNamespace(from_user=None, forum_topic_created=None)

    target = await resolve_target(
        make_message(reply_to_message=reply), TargetRef(user_id=123456), repos.seen_users
    )

    assert target.user_id == 123456


async def test_no_reply_and_no_reference_asks_for_target(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    with pytest.raises(ManualError) as info:
        await resolve_target(make_message(), None, repos.seen_users)

    assert info.value.text == ru.MANUAL_NO_TARGET


async def test_numeric_id_is_enriched_from_seen_users(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, 123456, username="Known", full_name="Иван")

    known = await resolve_target(make_message(), TargetRef(user_id=123456), repos.seen_users)
    unknown = await resolve_target(make_message(), TargetRef(user_id=654321), repos.seen_users)

    assert known == Target(123456, "Known", "Иван")
    assert unknown == Target(654321, None, "")


async def test_text_mention_keeps_its_own_name(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, 123456, username="old", full_name="Старое")

    target = await resolve_target(
        make_message(), TargetRef(user_id=123456, full_name="Новое"), repos.seen_users
    )

    assert target.full_name == "Новое"
    assert target.username == "old"


async def test_username_found_case_insensitively(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(CHAT_ID, USER, username="BobTheBuilder", full_name="Боб")
    await repos.seen_users.touch(-777, 999_999, username="BobTheBuilder")  # другой чат

    target = await resolve_target(
        make_message(), TargetRef(username="bobthebuilder"), repos.seen_users
    )

    assert target == Target(USER, "BobTheBuilder", "Боб")


async def test_unknown_username_hints_to_reply_or_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    with pytest.raises(ManualError) as info:
        await resolve_target(make_message(), TargetRef(username="ghost"), repos.seen_users)

    assert info.value.text == ru.MANUAL_UNKNOWN_USERNAME.format(username="@ghost")
    assert "ответьте командой на его сообщение" in info.value.text.lower()
    assert "укажите Telegram ID" in info.value.text


async def test_unknown_username_is_html_escaped(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    with pytest.raises(ManualError) as info:
        await resolve_target(make_message(), TargetRef(username="<b>x"), repos.seen_users)

    assert "<b>" not in info.value.text
    assert "&lt;b&gt;x" in info.value.text


def test_target_mention_forms() -> None:
    assert Target(1, "bob").mention == "@bob"
    assert Target(1, None, "Вася <и>").mention == ('<a href="tg://user?id=1">Вася &lt;и&gt;</a>')
    assert Target(1).mention == '<a href="tg://user?id=1">1</a>'


# --- ошибки Telegram ---------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        forbidden("Forbidden: bot was blocked"),
        bad_request("Bad Request: not enough rights to restrict/unrestrict chat member"),
        bad_request("Bad Request: user is an administrator of the chat"),
        bad_request("Bad Request: CHAT_ADMIN_REQUIRED"),
        bad_request("Bad Request: can't remove chat owner"),
    ],
)
def test_error_text_for_missing_rights(exc: TelegramAPIError) -> None:
    assert telegram_error_text(exc) == ru.MANUAL_TG_NO_RIGHTS


@pytest.mark.parametrize(
    "exc",
    [bad_request("Bad Request: user not found"), bad_request("Bad Request: USER_NOT_PARTICIPANT")],
)
def test_error_text_for_missing_user(exc: TelegramAPIError) -> None:
    assert telegram_error_text(exc) == ru.MANUAL_TG_NOT_FOUND


def test_error_text_for_other_errors_is_escaped() -> None:
    text = telegram_error_text(bad_request("Bad Request: <wat> happened"))

    assert text == ru.MANUAL_TG_ERROR.format(error="Bad Request: &lt;wat&gt; happened")


# --- mute / unmute -----------------------------------------------------------


async def test_mute_with_duration_restricts_and_records(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)

    outcome = await service.mute(
        CHAT_ID,
        Target(USER, "bob"),
        moderator_id=MODERATOR,
        duration=2 * HOUR,
        reason="спам",
        message_id=42,
    )

    assert outcome.ok
    assert outcome.text == ru.MANUAL_MUTED.format(
        who="@bob", duration="2 ч", reason=ru.MANUAL_REASON.format(reason="спам")
    )
    assert bot.of("restrict_chat_member") == [
        (
            (CHAT_ID, USER),
            {"permissions": MUTE_PERMISSIONS, "until_date": NOW + 2 * HOUR},
        )
    ]
    [record] = await punishments(repos)
    assert (record.kind, record.source, record.moderator_id) == ("mute", "manual", MODERATOR)
    assert record.until == NOW + 2 * HOUR
    assert record.reason == "спам"
    assert record.event_id == outcome.event_id
    assert record.revoked_at is None

    event = await repos.events.get(outcome.event_id)  # type: ignore[arg-type]
    assert event is not None
    assert (event.verdict, event.action, event.user_id, event.message_id) == (
        "block",
        "manual:mute",
        USER,
        42,
    )
    assert event.rule_id is None
    assert event.findings[0]["moderator_id"] == MODERATOR
    assert event.findings[0]["reason"] == "спам"


async def test_mute_without_duration_is_permanent(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)

    outcome = await service.mute(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert "навсегда" in (outcome.text or "")
    assert bot.of("restrict_chat_member")[0][1]["until_date"] is None
    [record] = await punishments(repos)
    assert record.until is None


async def test_reason_is_html_escaped_in_reply(db: aiosqlite.Connection) -> None:
    service, _, _ = build(db)

    outcome = await service.mute(
        CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR, reason="<script>"
    )

    assert "<script>" not in (outcome.text or "")
    assert "&lt;script&gt;" in (outcome.text or "")


async def test_anonymous_moderator_is_recorded_as_none(db: aiosqlite.Connection) -> None:
    service, _, repos = build(db)

    outcome = await service.ban(CHAT_ID, Target(USER, "bob"), moderator_id=None)

    assert outcome.ok
    [record] = await punishments(repos)
    assert record.moderator_id is None


# Каждая санкция проходит одну и ту же защиту.
SANCTIONS = {
    "mute": lambda s, t, m: s.mute(CHAT_ID, t, moderator_id=m),
    "ban": lambda s, t, m: s.ban(CHAT_ID, t, moderator_id=m),
    "kick": lambda s, t, m: s.kick(CHAT_ID, t, moderator_id=m),
    "warn": lambda s, t, m: s.warn(CHAT_ID, t, moderator_id=m),
}


@pytest.mark.parametrize("name", SANCTIONS)
async def test_protection_of_bot_self_and_admins(db: aiosqlite.Connection, name: str) -> None:
    service, bot, repos = build(db)
    bot.statuses = {10: "administrator", 11: "creator"}
    run = SANCTIONS[name]

    cases = [
        (Target(BOT_ID), MODERATOR, ru.MANUAL_PROTECT_BOT),
        (Target(MODERATOR), MODERATOR, ru.MANUAL_PROTECT_SELF),
        (Target(10), MODERATOR, ru.MANUAL_PROTECT_ADMIN),
        (Target(11), MODERATOR, ru.MANUAL_PROTECT_ADMIN),
    ]
    for target, moderator, expected in cases:
        outcome = await run(service, target, moderator)
        assert (outcome.ok, outcome.text) == (False, expected)

    for method in ("restrict_chat_member", "ban_chat_member", "unban_chat_member"):
        assert bot.of(method) == []
    for user_id in (BOT_ID, MODERATOR, 10, 11):
        assert await punishments(repos, user_id) == []
        assert await repos.warnings.count_active(CHAT_ID, user_id, now=NOW) == 0
    assert await repos.events.recent(chat_id=CHAT_ID) == []


@pytest.mark.parametrize("name", SANCTIONS)
async def test_whitelist_does_not_protect_from_manual_sanctions(
    db: aiosqlite.Connection, name: str
) -> None:
    service, _, repos = build(db)
    await repos.chats.get_or_create(CHAT_ID)
    await repos.whitelist.add(CHAT_ID, USER, added_by=MODERATOR)

    outcome = await SANCTIONS[name](service, Target(USER, "bob"), MODERATOR)

    assert outcome.ok
    assert len(await punishments(repos)) == 1


async def test_anonymous_moderator_cannot_punish_admin_either(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db)
    bot.statuses = {10: "administrator"}

    outcome = await service.ban(CHAT_ID, Target(10), moderator_id=None)

    assert outcome.text == ru.MANUAL_PROTECT_ADMIN


async def test_bot_that_is_not_admin_gets_clear_error(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db, FakeBot(bot_status="member"))

    outcome = await service.mute(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert not outcome.ok
    assert outcome.text == ru.MANUAL_BOT_NOT_ADMIN.format(rights=ru.MANUAL_RIGHT_RESTRICT)
    assert bot.of("restrict_chat_member") == []
    assert await punishments(repos) == []


async def test_bot_without_restrict_right_gets_clear_error(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db, FakeBot(can_restrict=False))

    for run in (SANCTIONS["mute"], SANCTIONS["ban"], SANCTIONS["kick"]):
        outcome = await run(service, Target(USER), MODERATOR)
        assert outcome.text == ru.MANUAL_BOT_NO_RIGHT.format(rights=ru.MANUAL_RIGHT_RESTRICT)

    assert bot.names() == []
    assert await punishments(repos) == []


async def test_bot_owner_status_passes_rights_check(db: aiosqlite.Connection) -> None:
    service, _, _ = build(db, FakeBot(bot_status="creator", can_restrict=False))

    outcome = await service.mute(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.ok


async def test_failure_to_read_bot_membership_is_reported(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db)
    bot.fail(f"get_chat_member:{BOT_ID}", forbidden("Forbidden: bot was kicked"))

    outcome = await service.mute(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert (outcome.ok, outcome.text) == (False, ru.MANUAL_TG_NO_RIGHTS)


async def test_unverifiable_target_is_not_punished(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    bot.fail(f"get_chat_member:{USER}", forbidden("Forbidden: no access"))

    outcome = await service.ban(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert (outcome.ok, outcome.text) == (False, ru.MANUAL_CANT_VERIFY)
    assert bot.of("ban_chat_member") == []
    assert await punishments(repos) == []


async def test_target_unknown_to_telegram_can_still_be_punished(
    db: aiosqlite.Connection,
) -> None:
    service, bot, _ = build(db)
    bot.fail(f"get_chat_member:{USER}", bad_request("Bad Request: user not found"))

    outcome = await service.ban(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.ok
    assert len(bot.of("ban_chat_member")) == 1


@pytest.mark.parametrize("name", ["mute", "ban", "kick"])
async def test_telegram_refusal_writes_nothing(db: aiosqlite.Connection, name: str) -> None:
    service, bot, repos = build(db)
    method = "restrict_chat_member" if name == "mute" else "ban_chat_member"
    bot.fail(method, bad_request("Bad Request: not enough rights to restrict"))

    outcome = await SANCTIONS[name](service, Target(USER), MODERATOR)

    assert (outcome.ok, outcome.text) == (False, ru.MANUAL_TG_NO_RIGHTS)
    assert outcome.event_id is None
    assert await punishments(repos) == []
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_unexpected_telegram_error_is_shown_escaped(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db)
    bot.fail("restrict_chat_member", bad_request("Bad Request: <boom>"))

    outcome = await service.mute(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.text == ru.MANUAL_TG_ERROR.format(error="Bad Request: &lt;boom&gt;")


async def test_unmute_restores_chat_default_permissions(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await service.mute(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR, duration=HOUR)

    outcome = await service.unmute(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert outcome.text == ru.MANUAL_UNMUTED.format(who="@bob")
    assert bot.of("get_chat") == [((CHAT_ID,), {})]
    assert bot.of("restrict_chat_member")[-1] == (
        (CHAT_ID, USER),
        {"permissions": CHAT_PERMISSIONS},
    )
    mute = (await punishments(repos))[0]
    assert mute.revoked_at == NOW
    assert await repos.punishments.list_active(CHAT_ID, USER, now=NOW) == []


async def test_unmute_falls_back_to_default_permissions(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db, FakeBot(permissions=None))

    outcome = await service.unmute(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.ok
    assert bot.of("restrict_chat_member")[0][1]["permissions"] == DEFAULT_PERMISSIONS
    assert DEFAULT_PERMISSIONS.can_send_messages is True


async def test_unmute_works_on_admin_but_checks_bot_rights(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db)
    bot.statuses = {10: "administrator"}

    assert (await service.unmute(CHAT_ID, Target(10), moderator_id=MODERATOR)).ok

    weak, _, _ = build(db, FakeBot(can_restrict=False))
    outcome = await weak.unmute(CHAT_ID, Target(USER), moderator_id=MODERATOR)
    assert outcome.text == ru.MANUAL_BOT_NO_RIGHT.format(rights=ru.MANUAL_RIGHT_RESTRICT)


async def test_unmute_get_chat_error_keeps_mute_record(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await service.mute(CHAT_ID, Target(USER), moderator_id=MODERATOR, duration=HOUR)
    bot.fail("get_chat", bad_request("Bad Request: chat not found"))

    outcome = await service.unmute(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert not outcome.ok
    assert (await punishments(repos))[0].revoked_at is None


# --- ban / unban / kick ------------------------------------------------------


async def test_ban_with_duration_and_permanent(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)

    timed = await service.ban(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR, duration=DAY)
    forever = await service.ban(CHAT_ID, Target(6, "eve"), moderator_id=MODERATOR)

    assert timed.ok and forever.ok
    assert bot.of("ban_chat_member") == [
        ((CHAT_ID, USER), {"until_date": NOW + DAY}),
        ((CHAT_ID, 6), {"until_date": None}),
    ]
    assert "1 д" in (timed.text or "")
    assert "навсегда" in (forever.text or "")
    [record] = await punishments(repos)
    assert (record.kind, record.source, record.until) == ("ban", "manual", NOW + DAY)
    event = await repos.events.get(timed.event_id)  # type: ignore[arg-type]
    assert event is not None and event.action == "manual:ban"


async def test_unban_uses_only_if_banned_and_revokes_record(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await service.ban(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    outcome = await service.unban(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert outcome.text == ru.MANUAL_UNBANNED.format(who="@bob")
    assert bot.of("unban_chat_member") == [((CHAT_ID, USER), {"only_if_banned": True})]
    assert (await punishments(repos))[0].revoked_at == NOW


async def test_unban_error_is_reported(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await service.ban(CHAT_ID, Target(USER), moderator_id=MODERATOR)
    bot.fail("unban_chat_member", bad_request("Bad Request: user not found"))

    outcome = await service.unban(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert (outcome.ok, outcome.text) == (False, ru.MANUAL_TG_NOT_FOUND)
    assert (await punishments(repos))[0].revoked_at is None


async def test_kick_is_ban_then_unban(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)

    outcome = await service.kick(
        CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR, reason="реклама"
    )

    assert outcome.ok
    assert bot.names() == ["ban_chat_member", "unban_chat_member"]
    assert bot.of("ban_chat_member") == [((CHAT_ID, USER), {})]
    assert bot.of("unban_chat_member") == [((CHAT_ID, USER), {"only_if_banned": True})]
    assert outcome.text == ru.MANUAL_KICKED.format(
        who="@bob", reason=ru.MANUAL_REASON.format(reason="реклама")
    )
    [record] = await punishments(repos)
    assert (record.kind, record.source, record.until) == ("kick", "manual", None)


async def test_kick_that_cannot_unban_is_recorded_as_ban(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    bot.fail("unban_chat_member", bad_request("Bad Request: not enough rights"))

    outcome = await service.kick(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok is False
    assert outcome.text == ru.MANUAL_KICK_PARTIAL.format(who="@bob")
    assert outcome.event_id is not None
    [record] = await punishments(repos)
    assert record.kind == "ban"


# --- warn --------------------------------------------------------------------


async def configure(
    repos: Repositories,
    *,
    limit: int = 3,
    action: str | None = None,
    duration: int = 0,
    mute: int = HOUR,
    ban: int = 0,
) -> None:
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.update(
        CHAT_ID,
        max_warnings=limit,
        limit_action=action,
        limit_duration=duration,
        mute_duration=mute,
        ban_duration=ban,
    )


async def add_auto_warnings(repos: Repositories, count: int) -> None:
    for _ in range(count):
        await repos.warnings.add(
            CHAT_ID, USER, rule_id="spam_links", reason="авто", ttl_seconds=DAY, now=NOW
        )


async def test_plain_warn_needs_no_telegram_rights(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db, FakeBot(bot_status="member"))

    outcome = await service.warn(
        CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR, reason="флуд", message_id=7
    )

    assert outcome.ok
    assert outcome.text == ru.MANUAL_WARNED.format(
        who="@bob", count=1, limit=3, reason=ru.MANUAL_REASON.format(reason="флуд")
    )
    assert bot.names() == []
    [warning] = await repos.warnings.list_active(CHAT_ID, USER, now=NOW)
    assert (warning.rule_id, warning.reason, warning.moderator_id) == ("manual", "флуд", MODERATOR)
    assert warning.expires_at == NOW + 7 * DAY
    [record] = await punishments(repos)
    assert (record.kind, record.source, record.event_id) == ("warn", "manual", outcome.event_id)
    event = await repos.events.get(outcome.event_id)  # type: ignore[arg-type]
    assert event is not None and event.action == "manual:warn" and event.message_id == 7


async def test_warn_without_reason_stores_manual_marker(db: aiosqlite.Connection) -> None:
    service, _, repos = build(db)

    await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    [warning] = await repos.warnings.list_active(CHAT_ID, USER, now=NOW)
    assert warning.reason == "manual"


async def test_warn_uses_custom_ttl(db: aiosqlite.Connection) -> None:
    service, _, repos = build(db, warn_ttl=DAY)

    await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    [warning] = await repos.warnings.list_active(CHAT_ID, USER, now=NOW)
    assert warning.expires_at == NOW + DAY


async def test_manual_warn_shares_counter_with_automatic_ones(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos)
    await add_auto_warnings(repos, 2)

    outcome = await service.warn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    # Третий варн (2 авто + 1 ручной) — лимит: мут по умолчанию.
    assert outcome.ok
    assert bot.of("restrict_chat_member") == [
        ((CHAT_ID, USER), {"permissions": MUTE_PERMISSIONS, "until_date": NOW + HOUR})
    ]
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 3
    assert outcome.text is not None and "3 из 3" in outcome.text


async def test_expired_and_revoked_warnings_do_not_count(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos)
    await repos.warnings.add(CHAT_ID, USER, ttl_seconds=DAY, now=NOW - 10 * DAY)
    old = await repos.warnings.add(CHAT_ID, USER, ttl_seconds=DAY * 30, now=NOW - DAY)
    await repos.warnings.revoke(old, now=NOW)

    outcome = await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.text is not None and "1 из 3" in outcome.text
    assert bot.names() == []


async def test_default_policy_mutes_at_limit_keeps_counter_then_bans(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos = build(db)
    await configure(repos, mute=2 * HOUR, ban=0)

    for _ in range(3):
        assert (await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)).ok
    assert bot.names() == ["restrict_chat_member"]
    assert bot.of("restrict_chat_member")[0][1]["until_date"] == NOW + 2 * HOUR
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 3

    outcome = await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.ok
    assert bot.of("ban_chat_member") == [((CHAT_ID, USER), {"until_date": None})]
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 4
    kinds = sorted((p.kind, p.source) for p in await punishments(repos))
    assert kinds == [
        ("ban", "auto"),
        ("mute", "auto"),
        ("warn", "manual"),
        ("warn", "manual"),
        ("warn", "manual"),
        ("warn", "manual"),
    ]


async def test_default_policy_ban_uses_chat_ban_duration(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos, ban=DAY)
    await add_auto_warnings(repos, 3)

    await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert bot.of("ban_chat_member") == [((CHAT_ID, USER), {"until_date": NOW + DAY})]


async def test_warnaction_mute_resets_counter_and_uses_limit_duration(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=2, action="mute", duration=3 * HOUR)
    await add_auto_warnings(repos, 1)

    outcome = await service.warn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert bot.of("restrict_chat_member")[0][1]["until_date"] == NOW + 3 * HOUR
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 0
    assert outcome.text == ru.MANUAL_WARNED_LIMIT.format(
        who="@bob",
        count=2,
        limit=2,
        action=ru.MANUAL_LIMIT_MUTE.format(duration="3 ч"),
        reason="",
    )
    escalation = [p for p in await punishments(repos) if p.kind == "mute"]
    assert len(escalation) == 1
    assert escalation[0].source == "auto"
    assert escalation[0].until == NOW + 3 * HOUR
    assert escalation[0].moderator_id == MODERATOR
    assert escalation[0].reason.startswith("лимит варнов")


async def test_warnaction_mute_without_duration_uses_chat_mute_duration(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=1, action="mute", duration=0, mute=5 * HOUR)

    await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert bot.of("restrict_chat_member")[0][1]["until_date"] == NOW + 5 * HOUR


async def test_warnaction_kick_resets_counter(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=2, action="kick")
    await add_auto_warnings(repos, 1)

    outcome = await service.warn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert bot.names() == ["ban_chat_member", "unban_chat_member"]
    assert bot.of("ban_chat_member") == [((CHAT_ID, USER), {})]
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 0
    assert outcome.text is not None and ru.MANUAL_LIMIT_KICK in outcome.text
    assert "kick" in {p.kind for p in await punishments(repos)}


async def test_warnaction_kick_that_leaves_user_banned_reports_failure(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=1, action="kick")
    bot.fail("unban_chat_member", bad_request("Bad Request: not enough rights"))

    outcome = await service.warn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok is False
    assert outcome.text == ru.MANUAL_KICK_PARTIAL.format(who="@bob")
    assert "ban" in {p.kind for p in await punishments(repos)}
    assert "kick" not in {p.kind for p in await punishments(repos)}


async def test_warnaction_ban_keeps_counter(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=2, action="ban", duration=7 * DAY)
    await add_auto_warnings(repos, 1)

    outcome = await service.warn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert bot.of("ban_chat_member") == [((CHAT_ID, USER), {"until_date": NOW + 7 * DAY})]
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 2
    assert outcome.text is not None
    assert ru.MANUAL_LIMIT_BAN.format(duration="7 д") in outcome.text


async def test_warnaction_ban_without_duration_is_permanent(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=1, action="ban", duration=0, ban=0)

    outcome = await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.ok
    assert bot.of("ban_chat_member")[0][1]["until_date"] is None
    assert outcome.text is not None and "навсегда" in outcome.text


async def test_manual_warn_and_auto_pipeline_agree_on_the_same_chat(
    db: aiosqlite.Connection,
) -> None:
    from app.services.strikes import StrikePolicy

    service, _, repos = build(db)
    await configure(repos, limit=3, action="ban", duration=HOUR)
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    policy = StrikePolicy.from_chat(chat)

    decision = policy.escalate(2)

    assert decision.punishment is Punishment.BAN
    assert decision.duration == HOUR
    assert decision.reset_warnings is False


async def test_warn_at_limit_requires_bot_rights_and_adds_nothing(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos = build(db, FakeBot(can_restrict=False))
    await configure(repos, limit=1)

    outcome = await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.text == ru.MANUAL_BOT_NO_RIGHT.format(rights=ru.MANUAL_RIGHT_RESTRICT)
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 0
    assert await punishments(repos) == []


async def test_telegram_failure_at_limit_keeps_warning_and_says_so(
    db: aiosqlite.Connection,
) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=1, action="mute")
    bot.fail("restrict_chat_member", bad_request("Bad Request: not enough rights"))

    outcome = await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert (outcome.ok, outcome.text) == (False, ru.MANUAL_TG_NO_RIGHTS)
    assert outcome.event_id is not None
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 1
    assert [p.kind for p in await punishments(repos)] == ["warn"]


# --- unwarn ------------------------------------------------------------------


async def test_unwarn_revokes_all_active_warnings(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    await configure(repos, limit=10)
    for _ in range(2):
        await service.warn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)
    await add_auto_warnings(repos, 1)

    outcome = await service.unwarn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert outcome.text == ru.MANUAL_UNWARNED.format(who="@bob", count=3)
    assert await repos.warnings.count_active(CHAT_ID, USER, now=NOW) == 0
    assert all(p.revoked_at == NOW for p in await punishments(repos) if p.kind == "warn")
    assert bot.names() == []


async def test_unwarn_without_warnings_says_so(db: aiosqlite.Connection) -> None:
    service, _, _ = build(db)

    outcome = await service.unwarn(CHAT_ID, Target(USER, "bob"), moderator_id=MODERATOR)

    assert outcome.ok
    assert outcome.text == ru.MANUAL_UNWARN_NONE.format(who="@bob")


async def test_warn_after_unwarn_starts_from_one(db: aiosqlite.Connection) -> None:
    service, _, repos = build(db)
    await configure(repos)
    await add_auto_warnings(repos, 2)
    await service.unwarn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    outcome = await service.warn(CHAT_ID, Target(USER), moderator_id=MODERATOR)

    assert outcome.text is not None and "1 из 3" in outcome.text


# --- dm ----------------------------------------------------------------------


async def test_dm_deletes_message_and_command_and_logs(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=51, author_id=USER, moderator_id=MODERATOR
    )

    assert outcome.ok
    assert outcome.text is None
    assert bot.of("delete_message") == [((CHAT_ID, 50), {}), ((CHAT_ID, 51), {})]
    event = await repos.events.get(outcome.event_id)  # type: ignore[arg-type]
    assert event is not None
    assert (event.action, event.user_id, event.message_id) == ("manual:dm", USER, 50)
    assert await punishments(repos) == []


async def test_dm_does_not_protect_admin_messages(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db)
    bot.statuses = {USER: "administrator"}

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=None, author_id=USER, moderator_id=MODERATOR
    )

    assert outcome.ok
    assert bot.of("delete_message") == [((CHAT_ID, 50), {})]


async def test_dm_requires_delete_right(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db, FakeBot(can_delete=False))

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=51, author_id=USER, moderator_id=MODERATOR
    )

    assert outcome.text == ru.MANUAL_BOT_NO_RIGHT.format(rights=ru.MANUAL_RIGHT_DELETE)
    assert bot.of("delete_message") == []


async def test_dm_ignores_restrict_right(db: aiosqlite.Connection) -> None:
    service, _, _ = build(db, FakeBot(can_restrict=False))

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=None, author_id=USER, moderator_id=MODERATOR
    )

    assert outcome.ok


async def test_dm_survives_missing_command_message(db: aiosqlite.Connection) -> None:
    service, bot, _ = build(db)
    bot.fail("delete_message", None, bad_request("Bad Request: message to delete not found"))

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=51, author_id=USER, moderator_id=MODERATOR
    )

    assert outcome.ok


async def test_dm_reports_failure_to_delete_target(db: aiosqlite.Connection) -> None:
    service, bot, repos = build(db)
    bot.fail("delete_message", bad_request("Bad Request: message can't be deleted"))

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=51, author_id=USER, moderator_id=MODERATOR
    )

    assert outcome.ok is False
    assert outcome.text == ru.MANUAL_TG_ERROR.format(
        error="Bad Request: message can&#x27;t be deleted"
    )
    assert len(bot.of("delete_message")) == 1  # команду не трогаем, раз цель не удалилась
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_dm_without_known_author_logs_nothing(db: aiosqlite.Connection) -> None:
    service, _, repos = build(db)

    outcome = await service.delete_messages(
        CHAT_ID, message_id=50, command_message_id=None, author_id=None, moderator_id=MODERATOR
    )

    assert outcome.ok
    assert outcome.event_id is None
    assert await repos.events.recent(chat_id=CHAT_ID) == []
