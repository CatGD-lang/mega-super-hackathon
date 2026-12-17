"""Хендлеры extras: /stopword, /un, /setlog, /testlog, /dellog, /rules, /setrules, /me."""

from __future__ import annotations

import time
from types import SimpleNamespace
from xml.etree import ElementTree

import aiosqlite
import pytest
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.methods import SendMessage

from app.analysis.stopwords import MAX_LENGTH, MAX_WORDS
from app.commands import HANDLERS, Access, get_spec, implemented_commands
from app.db.repositories import Repositories
from app.handlers.extras import (
    cmd_dellog,
    cmd_me,
    cmd_rules,
    cmd_setlog,
    cmd_setrules,
    cmd_stopword,
    cmd_testlog,
    cmd_un,
)
from app.services.chat_rules import RULES_MAX_LENGTH, RulesRepository
from app.services.stopwords import StopwordService
from app.texts import ru

CHAT_ID = -1001
USER_ID = 42
TARGET_ID = 555_000_111
LOG_ID = -1009876543210
NOW = 1_800_000_000


class FakeMessage:
    def __init__(
        self,
        *,
        chat_type: str = "supergroup",
        reply_user: SimpleNamespace | None = None,
    ) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Тестовый чат")
        self.from_user = SimpleNamespace(id=USER_ID, username="boss", full_name="Босс")
        self.reply_to_message = (
            SimpleNamespace(from_user=reply_user, forum_topic_created=None)
            if reply_user is not None
            else None
        )
        self.entities: list[object] = []
        self.text = ""
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


class FakeBot:
    def __init__(self) -> None:
        self.id = 999
        self.member_status = "restricted"
        self.admin_of: set[int] = {LOG_ID}
        self.chat_type = "channel"
        self.get_chat_fails = False
        self.restrict_fails = False
        self.send_error: str | None = None
        self.restricted: list[tuple[int, int, object]] = []
        self.sent: list[tuple[int, str]] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        if user_id == USER_ID:
            admin = chat_id in self.admin_of
            return SimpleNamespace(status="administrator" if admin else "member")
        return SimpleNamespace(status=self.member_status)

    async def get_chat(self, chat_id: int | str) -> object:
        if self.get_chat_fails:
            raise TelegramAPIError(method=None, message="chat not found")  # type: ignore[arg-type]
        numeric = chat_id if isinstance(chat_id, int) else LOG_ID
        return SimpleNamespace(
            id=numeric,
            type=self.chat_type,
            permissions=SimpleNamespace(can_send_messages=True),
        )

    async def restrict_chat_member(
        self, chat_id: int, user_id: int, *, permissions: object
    ) -> None:
        if self.restrict_fails:
            raise TelegramAPIError(method=None, message="not enough rights")  # type: ignore[arg-type]
        self.restricted.append((chat_id, user_id, permissions))

    async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
        if self.send_error:
            raise TelegramAPIError(method=None, message=self.send_error)  # type: ignore[arg-type]
        self.sent.append((chat_id, text))


@pytest.fixture
def repos(db: aiosqlite.Connection) -> Repositories:
    return Repositories.from_connection(db)


def args(text: str | None) -> CommandObject:
    return CommandObject(args=text)


def target_user(user_id: int = TARGET_ID, username: str | None = "victim") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=username, full_name="Жертва", is_bot=False)


# --- реестр ------------------------------------------------------------------


def test_commands_are_registered_and_implemented() -> None:
    names = {"stopword", "un", "setlog", "testlog", "dellog", "rules", "setrules", "me"}
    assert names <= {spec.name for spec in implemented_commands()}
    assert names <= set(HANDLERS)


def test_access_levels() -> None:
    for name in ("stopword", "un", "setrules", "setlog", "testlog", "dellog"):
        assert get_spec(name).access is Access.MODERATOR
    for name in ("rules", "me"):
        assert get_spec(name).access is Access.ALL


# --- /stopword ---------------------------------------------------------------


async def test_stopword_denied_for_regular_member(repos: Repositories) -> None:
    message = FakeMessage()
    await cmd_stopword(message, args("add спам"), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]
    assert message.answers == [ru.ADMIN_ONLY]
    assert (await StopwordService(repos.filters).get(CHAT_ID)).words == ()


async def test_stopword_denied_for_auditor_but_allowed_for_moderator(repos: Repositories) -> None:
    denied = FakeMessage()
    await cmd_stopword(denied, args("add спам"), FakeBot(), repos, Access.AUDITOR)  # type: ignore[arg-type]
    assert denied.answers == [ru.ADMIN_ONLY]

    allowed = FakeMessage()
    await cmd_stopword(allowed, args("add спам"), FakeBot(), repos, Access.MODERATOR)  # type: ignore[arg-type]
    assert allowed.answers == [ru.STOPWORD_ADDED.format(word="спам", count=1, limit=MAX_WORDS)]


async def test_stopword_add_list_del(repos: Repositories) -> None:
    bot = FakeBot()
    message = FakeMessage()
    run = lambda text: cmd_stopword(message, args(text), bot, repos, Access.ADMIN)  # type: ignore[arg-type]  # noqa: E731

    await run("add Казино")
    await run("добавить с п а м")
    await run("list")
    words = (await StopwordService(repos.filters).get(CHAT_ID)).words
    assert words == ("казино", "спам")
    assert "<code>казино</code>" in message.answers[-1]
    assert "<code>спам</code>" in message.answers[-1]

    await run("add КАЗИНО")
    assert message.answers[-1] == ru.STOPWORD_EXISTS.format(word="казино")

    await run("del Казино")
    assert message.answers[-1] == ru.STOPWORD_REMOVED.format(word="казино")
    await run("del казино")
    assert message.answers[-1] == ru.STOPWORD_NOT_FOUND
    assert (await StopwordService(repos.filters).get(CHAT_ID)).words == ("спам",)


async def test_stopword_empty_list_and_default_action(repos: Repositories) -> None:
    message = FakeMessage()
    await cmd_stopword(message, args(None), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [ru.STOPWORD_EMPTY]


async def test_stopword_usage_for_unknown_action(repos: Repositories) -> None:
    message = FakeMessage()
    await cmd_stopword(message, args("fly"), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [ru.STOPWORD_USAGE.format(limit=MAX_WORDS, max_length=MAX_LENGTH)]


async def test_stopword_validation_errors(repos: Repositories) -> None:
    bot = FakeBot()
    message = FakeMessage()
    await cmd_stopword(message, args("add"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_stopword(message, args("add !!!"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_stopword(message, args("add я"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_stopword(message, args("add " + "а" * (MAX_LENGTH + 1)), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_stopword(message, args("del"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]

    assert message.answers == [
        ru.STOPWORD_NEED_WORD.format(action="add"),
        ru.STOPWORD_BLANK,
        ru.STOPWORD_TOO_SHORT.format(min_length=2),
        ru.STOPWORD_TOO_LONG.format(max_length=MAX_LENGTH),
        ru.STOPWORD_NEED_WORD.format(action="del"),
    ]


async def test_stopword_limit_of_words(repos: Repositories) -> None:
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)
    for index in range(MAX_WORDS):
        await service.add(CHAT_ID, f"слово{index}")
    message = FakeMessage()

    await cmd_stopword(message, args("add лишнее"), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]

    assert message.answers == [ru.STOPWORD_LIMIT.format(limit=MAX_WORDS)]
    assert len((await service.get(CHAT_ID)).words) == MAX_WORDS


async def test_stopword_long_list_is_truncated(repos: Repositories) -> None:
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)
    for index in range(MAX_WORDS):
        await service.add(CHAT_ID, "абвгдежзиклмнопрстуфхцчшщ" + f"слово{index}")
    message = FakeMessage()

    await cmd_stopword(message, args("list"), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]

    assert len(message.answers[0]) < 4096
    assert "и ещё" in message.answers[0]


async def test_stopword_list_with_emoji_fits_telegram_limit(repos: Repositories) -> None:
    await repos.chats.get_or_create(CHAT_ID)
    service = StopwordService(repos.filters)
    for index in range(MAX_WORDS):
        await service.add(CHAT_ID, f"слово{index}<&" + "😀" * 50)
    message = FakeMessage()

    await cmd_stopword(message, args("list"), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]

    (answer,) = message.answers
    card = ElementTree.fromstring(f"<card>{answer}</card>")
    plain = "".join(card.itertext())
    assert len(plain.encode("utf-16-le")) // 2 <= 4096
    shown = [item.text for item in card.findall("code")]
    words = (await service.get(CHAT_ID)).words
    assert 0 < len(shown) < len(words) == MAX_WORDS
    assert shown == list(words[:len(shown)])
    assert plain.endswith(f"и ещё {len(words) - len(shown)}")


async def test_stopword_weight(repos: Repositories) -> None:
    bot = FakeBot()
    message = FakeMessage()
    for text in ("weight", "weight 80", "weight 0", "weight 101", "weight abc", "weight 8.5"):
        await cmd_stopword(message, args(text), bot, repos, Access.ADMIN)  # type: ignore[arg-type]

    bad = ru.STOPWORD_WEIGHT_BAD.format(min_score=1, max_score=100)
    assert message.answers == [
        ru.STOPWORD_WEIGHT_CURRENT.format(score=35),
        ru.STOPWORD_WEIGHT_SET.format(score=80),
        bad,
        bad,
        bad,
        bad,
    ]
    assert (await StopwordService(repos.filters).get(CHAT_ID)).score == 80


async def test_stopword_html_is_escaped(repos: Repositories) -> None:
    message = FakeMessage()
    await cmd_stopword(message, args("add <b>ok</b>"), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]
    assert "<b>ok" not in message.answers[0]
    assert "&lt;" in message.answers[0]


# --- /un ---------------------------------------------------------------------


async def test_un_denied_for_regular_member(repos: Repositories) -> None:
    message = FakeMessage(reply_user=target_user())
    await cmd_un(message, args(None), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]
    assert message.answers == [ru.ADMIN_ONLY]
    assert not await repos.immunities.is_active(CHAT_ID, TARGET_ID, now=int(time.time()))


async def test_un_by_reply_grants_five_minutes(repos: Repositories) -> None:
    bot = FakeBot()
    bot.member_status = "member"
    message = FakeMessage(reply_user=target_user())
    before = int(time.time())

    await cmd_un(message, args(None), bot, repos, Access.MODERATOR)  # type: ignore[arg-type]

    until = await repos.immunities.until(CHAT_ID, TARGET_ID, now=before)
    assert until is not None
    assert before + 300 <= until <= int(time.time()) + 300
    async with repos.immunities.conn.execute(
        "SELECT granted_by FROM immunities WHERE user_id = ?", (TARGET_ID,)
    ) as cur:
        assert (await cur.fetchone())["granted_by"] == USER_ID
    assert "5 мин" in message.answers[0]
    assert "@victim" in message.answers[0]
    assert bot.restricted == []


async def test_un_by_id_and_unknown_username(repos: Repositories) -> None:
    bot = FakeBot()
    bot.member_status = "member"
    message = FakeMessage()

    await cmd_un(message, args(str(TARGET_ID)), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert await repos.immunities.is_active(CHAT_ID, TARGET_ID, now=int(time.time()))

    message.answers.clear()
    await cmd_un(message, args("@nobody"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [ru.MANUAL_UNKNOWN_USERNAME.format(username="@nobody")]


async def test_un_by_seen_username(repos: Repositories) -> None:
    await repos.seen_users.touch(CHAT_ID, TARGET_ID, username="victim", full_name="Жертва")
    bot = FakeBot()
    bot.member_status = "member"
    message = FakeMessage()

    await cmd_un(message, args("@Victim"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]

    assert await repos.immunities.is_active(CHAT_ID, TARGET_ID, now=int(time.time()))


async def test_un_without_target_shows_usage(repos: Repositories) -> None:
    message = FakeMessage()
    await cmd_un(message, args(None), FakeBot(), repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [ru.UN_USAGE.format(minutes=5)]


async def test_un_lifts_restriction_and_revokes_mute(repos: Repositories) -> None:
    now = int(time.time())
    await repos.punishments.add(
        CHAT_ID, TARGET_ID, "mute", source="auto", until=now + 3600, now=now
    )
    bot = FakeBot()
    message = FakeMessage(reply_user=target_user())

    await cmd_un(message, args(None), bot, repos, Access.MODERATOR)  # type: ignore[arg-type]

    assert [(c, u) for c, u, _ in bot.restricted] == [(CHAT_ID, TARGET_ID)]
    assert ru.UN_LIFTED.format(who="@victim") in message.answers[0]
    assert await repos.punishments.list_active(CHAT_ID, TARGET_ID, now=now) == []


async def test_un_reports_failed_lift_and_keeps_mute(repos: Repositories) -> None:
    now = int(time.time())
    await repos.punishments.add(
        CHAT_ID, TARGET_ID, "mute", source="auto", until=now + 3600, now=now
    )
    bot = FakeBot()
    bot.restrict_fails = True
    message = FakeMessage(reply_user=target_user())

    await cmd_un(message, args(None), bot, repos, Access.MODERATOR)  # type: ignore[arg-type]

    assert ru.UN_LIFT_FAILED in message.answers[0]
    assert await repos.immunities.is_active(CHAT_ID, TARGET_ID, now=now)
    assert len(await repos.punishments.list_active(CHAT_ID, TARGET_ID, now=now)) == 1


# --- журнал-канал ------------------------------------------------------------


async def test_log_commands_denied_for_regular_member(repos: Repositories) -> None:
    for handler_, extra in (
        (cmd_setlog, args(str(LOG_ID))),
        (cmd_testlog, None),
        (cmd_dellog, None),
    ):
        message = FakeMessage()
        call = (message, extra, FakeBot(), repos, Access.ALL)
        if extra is None:
            call = (message, FakeBot(), repos, Access.ALL)
        await handler_(*call)  # type: ignore[arg-type]
        assert message.answers == [ru.ADMIN_ONLY]


async def test_setlog_links_channel_and_writes_note(repos: Repositories) -> None:
    bot = FakeBot()
    message = FakeMessage()

    await cmd_setlog(message, args(str(LOG_ID)), bot, repos, Access.MODERATOR)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.log_channel_id == LOG_ID
    assert message.answers == [ru.LOG_SET.format(channel_id=LOG_ID)]
    assert bot.sent and bot.sent[0][0] == LOG_ID


async def test_setlog_by_name_and_replace(repos: Repositories) -> None:
    bot = FakeBot()
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.chats.update(CHAT_ID, log_channel_id=-1005555555555)
    message = FakeMessage()

    await cmd_setlog(message, args("@mylogchannel"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]

    assert message.answers == [ru.LOG_REPLACED.format(old=-1005555555555, channel_id=LOG_ID)]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.log_channel_id == LOG_ID


async def test_setlog_rejections(repos: Repositories) -> None:
    message = FakeMessage()
    bot = FakeBot()

    await cmd_setlog(message, args(None), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_setlog(message, args("канал"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    bot.get_chat_fails = True
    await cmd_setlog(message, args(str(LOG_ID)), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    bot.get_chat_fails = False
    bot.chat_type = "private"
    await cmd_setlog(message, args("123456789"), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    bot.chat_type = "channel"
    bot.admin_of = set()
    await cmd_setlog(message, args(str(LOG_ID)), bot, repos, Access.ADMIN)  # type: ignore[arg-type]
    bot.admin_of = {LOG_ID}
    bot.send_error = "bot is not a member"
    await cmd_setlog(message, args(str(LOG_ID)), bot, repos, Access.ADMIN)  # type: ignore[arg-type]

    assert message.answers[:5] == [
        ru.LOG_USAGE,
        ru.LOG_BAD_TARGET,
        ru.LOG_NOT_FOUND,
        ru.LOG_PRIVATE_CHAT,
        ru.LOG_NOT_ADMIN,
    ]
    assert message.answers[5] == ru.LOG_CANT_WRITE
    chat = await repos.chats.get(CHAT_ID)
    assert chat is None or chat.log_channel_id is None


async def test_testlog_and_dellog(repos: Repositories) -> None:
    bot = FakeBot()
    message = FakeMessage()

    await cmd_testlog(message, bot, repos, Access.MODERATOR)  # type: ignore[arg-type]
    await cmd_dellog(message, bot, repos, Access.MODERATOR)  # type: ignore[arg-type]
    assert message.answers == [ru.LOG_NOT_SET, ru.LOG_NOT_SET]

    message.answers.clear()
    await repos.chats.update(CHAT_ID, log_channel_id=LOG_ID)
    await cmd_testlog(message, bot, repos, Access.MODERATOR)  # type: ignore[arg-type]
    assert message.answers == [ru.LOG_TEST_OK.format(channel_id=LOG_ID)]
    assert bot.sent[-1][0] == LOG_ID

    bot.send_error = "forbidden"
    await cmd_testlog(message, bot, repos, Access.MODERATOR)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.LOG_TEST_FAILED

    await cmd_dellog(message, bot, repos, Access.MODERATOR)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.LOG_DELETED
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.log_channel_id is None


# --- /rules и /setrules ------------------------------------------------------


async def test_rules_empty_set_show_and_clear(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    bot = FakeBot()
    message = FakeMessage()

    await cmd_rules(message, bot, db, Access.ALL)  # type: ignore[arg-type]
    assert message.answers == [ru.RULES_EMPTY]

    await cmd_setrules(  # type: ignore[arg-type]
        message, args("1. Без рекламы\n2. <b>Без</b> мата"), bot, db, repos, Access.MODERATOR
    )
    assert message.answers[-1] == ru.SETRULES_SET.format(
        length=len("1. Без рекламы\n2. <b>Без</b> мата")
    )

    await cmd_rules(message, bot, db, Access.ALL)  # type: ignore[arg-type]
    shown = message.answers[-1]
    assert "1. Без рекламы\n2. <b>Без</b> мата" in shown

    await cmd_setrules(message, args("off"), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.SETRULES_CLEARED
    await cmd_setrules(message, args("сброс"), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.SETRULES_NOTHING
    await cmd_rules(message, bot, db, Access.ALL)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.RULES_EMPTY


async def test_rules_render_links_and_escape_text(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    bot, message = FakeBot(), FakeMessage()
    text = '<i>A & B</i>\n1 < 2; <a href="https://example.com/?a=1&b=2">ссылка</a>'
    await cmd_setrules(message, args(text), bot, db, repos, Access.MODERATOR)  # type: ignore[arg-type]
    await cmd_rules(message, bot, db, Access.ALL)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.RULES_SHOW.format(
        text='<i>A &amp; B</i>\n1 &lt; 2; <a href="https://example.com/?a=1&amp;b=2">ссылка</a>'
    )


@pytest.mark.parametrize(
    "text",
    [
        "<b>не закрыт",
        "<b><i>перепутано</b></i>",
        "<script>alert(1)</script>",
        '<a href="javascript:alert(1)">ссылка</a>',
        '<b onclick="alert(1)">стиль</b>',
    ],
)
async def test_invalid_rules_html_keeps_previous_rules(
    db: aiosqlite.Connection, repos: Repositories, text: str
) -> None:
    bot, message = FakeBot(), FakeMessage()
    await repos.chats.get_or_create(CHAT_ID)
    rules = RulesRepository(db)
    await rules.set(CHAT_ID, "Прежние правила")
    await cmd_setrules(message, args(text), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [ru.SETRULES_BAD_HTML]
    assert await rules.get(CHAT_ID) == "Прежние правила"


async def test_legacy_rules_with_invalid_markup_remain_readable(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    await repos.chats.get_or_create(CHAT_ID)
    await RulesRepository(db).set(CHAT_ID, "Не пишите <script>")
    message = FakeMessage()
    await cmd_rules(message, FakeBot(), db, Access.ALL)  # type: ignore[arg-type]
    assert message.answers == [ru.RULES_SHOW.format(text="Не пишите &lt;script&gt;")]


async def test_rules_fallback_when_telegram_rejects_markup(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    class RejectMarkup(FakeMessage):
        async def answer(self, text: str, **kwargs: object) -> None:
            if "<i>" in text:
                raise TelegramBadRequest(
                    method=SendMessage(chat_id=CHAT_ID, text=text), message="Can't parse entities"
                )
            await super().answer(text, **kwargs)

    await repos.chats.get_or_create(CHAT_ID)
    await RulesRepository(db).set(CHAT_ID, "<i>Правило</i>")
    message = RejectMarkup()
    await cmd_rules(message, FakeBot(), db, Access.ALL)  # type: ignore[arg-type]
    assert message.answers == [ru.RULES_SHOW.format(text="&lt;i&gt;Правило&lt;/i&gt;")]


async def test_setrules_denied_for_regular_member(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    message = FakeMessage()
    await cmd_setrules(message, args("текст"), FakeBot(), db, repos, Access.ALL)  # type: ignore[arg-type]
    assert message.answers == [ru.ADMIN_ONLY]
    async with db.execute("SELECT COUNT(*) FROM chat_rules") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_setrules_usage_and_length_limit(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    bot = FakeBot()
    message = FakeMessage()

    await cmd_setrules(message, args(None), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert ru.SETRULES_CURRENT_NONE in message.answers[-1]

    too_long = "а" * (RULES_MAX_LENGTH + 1)
    await cmd_setrules(message, args(too_long), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.SETRULES_TOO_LONG.format(
        length=len(too_long), limit=RULES_MAX_LENGTH
    )

    exact = "б" * RULES_MAX_LENGTH
    await cmd_setrules(message, args(exact), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.SETRULES_SET.format(length=RULES_MAX_LENGTH)

    await cmd_setrules(message, args(None), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    assert ru.SETRULES_CURRENT_SET.format(length=RULES_MAX_LENGTH) in message.answers[-1]


async def test_rules_are_per_chat_and_overwritten(
    db: aiosqlite.Connection, repos: Repositories
) -> None:
    bot = FakeBot()
    message = FakeMessage()
    await cmd_setrules(message, args("первые"), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_setrules(message, args("вторые"), bot, db, repos, Access.ADMIN)  # type: ignore[arg-type]
    await cmd_rules(message, bot, db, Access.ALL)  # type: ignore[arg-type]
    assert "вторые" in message.answers[-1]
    assert "первые" not in message.answers[-1]

    other = FakeMessage()
    other.chat.id = CHAT_ID - 1
    await cmd_rules(other, bot, db, Access.ALL)  # type: ignore[arg-type]
    assert other.answers == [ru.RULES_EMPTY]


# --- /me ---------------------------------------------------------------------


async def test_me_for_self_without_data(repos: Repositories) -> None:
    message = FakeMessage()
    await cmd_me(message, args(None), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]
    text = message.answers[0]
    assert text.startswith(ru.STATUS_SELF)
    assert f"В чате с: {ru.STATUS_UNKNOWN}" in text
    assert "Действующие предупреждения: 0/3" in text
    assert f"Действующие ограничения: {ru.STATUS_NO_PUNISHMENTS}" in text


async def test_me_shows_join_date_warnings_and_punishments(repos: Repositories) -> None:
    now = int(time.time())
    joined = 1_700_000_000  # 14.11.2023 UTC
    await repos.seen_users.touch(CHAT_ID, USER_ID, username="boss", joined=True, now=joined)
    await repos.warnings.add(CHAT_ID, USER_ID, ttl_seconds=3600, now=now)
    await repos.warnings.add(CHAT_ID, USER_ID, ttl_seconds=3600, now=now)
    await repos.warnings.add(CHAT_ID, USER_ID, ttl_seconds=10, now=now - 100)  # истёк
    await repos.punishments.add(CHAT_ID, USER_ID, "mute", source="auto", until=now + 3600, now=now)
    await repos.punishments.add(CHAT_ID, USER_ID, "ban", source="manual", now=now)
    await repos.punishments.add(CHAT_ID, USER_ID, "kick", source="manual", now=now)  # разовое
    await repos.punishments.add(
        CHAT_ID, USER_ID, "mute", source="auto", until=now - 5, now=now - 99
    )
    message = FakeMessage()

    await cmd_me(message, args(None), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]

    text = message.answers[0]
    assert "В чате с: 14.11.2023 UTC" in text
    assert "Действующие предупреждения: 2/3" in text
    assert "блокировка (без срока)" in text
    assert "запрет писать (до " in text
    assert "исключение" not in text


async def test_me_splits_long_punishment_list(repos: Repositories) -> None:
    untils = [4_000_000_000 + i * 60 for i in range(100)]
    for until in untils:
        await repos.punishments.add(
            CHAT_ID, TARGET_ID, "mute", source="manual", until=until, now=NOW
        )
    target = target_user(username=None)
    target.full_name = "Участник <&> " + "😀" * 32
    message = FakeMessage(reply_user=target)

    await cmd_me(message, args(None), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]

    assert len(message.answers) > 1
    entries = []
    for answer in message.answers:
        plain = "".join(ElementTree.fromstring(f"<card>{answer}</card>").itertext())
        assert len(plain.encode("utf-16-le")) // 2 <= 4096
        assert target.full_name in plain
        entries.extend(plain.partition("Действующие ограничения: ")[2].splitlines()[0].split(", "))
    dates = [time.strftime("%d.%m.%Y %H:%M", time.gmtime(until)) for until in reversed(untils)]
    assert entries == [f"запрет писать (до {date} UTC)" for date in dates]


async def test_me_ignores_revoked_punishment(repos: Repositories) -> None:
    now = int(time.time())
    punishment_id = await repos.punishments.add(
        CHAT_ID, USER_ID, "mute", source="auto", until=now + 3600, now=now
    )
    await repos.punishments.revoke(punishment_id, now=now)
    message = FakeMessage()

    await cmd_me(message, args(None), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]

    assert f"Действующие ограничения: {ru.STATUS_NO_PUNISHMENTS}" in message.answers[0]


async def test_me_for_other_user_by_reply_and_id(repos: Repositories) -> None:
    now = int(time.time())
    await repos.warnings.add(CHAT_ID, TARGET_ID, ttl_seconds=3600, now=now)
    bot = FakeBot()

    by_reply = FakeMessage(reply_user=target_user())
    await cmd_me(by_reply, args(None), bot, repos, Access.ALL)  # type: ignore[arg-type]
    assert by_reply.answers[0].startswith(ru.STATUS_OTHER.format(who="@victim"))
    assert "Действующие предупреждения: 1/3" in by_reply.answers[0]

    by_id = FakeMessage()
    await cmd_me(by_id, args(str(TARGET_ID)), bot, repos, Access.ALL)  # type: ignore[arg-type]
    assert "Действующие предупреждения: 1/3" in by_id.answers[0]

    unknown = FakeMessage()
    await cmd_me(unknown, args("@ghost"), bot, repos, Access.ALL)  # type: ignore[arg-type]
    assert unknown.answers == [ru.MANUAL_UNKNOWN_USERNAME.format(username="@ghost")]


async def test_me_uses_chat_warn_limit(repos: Repositories) -> None:
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.chats.update(CHAT_ID, max_warnings=5)
    message = FakeMessage()

    await cmd_me(message, args(None), FakeBot(), repos, Access.ALL)  # type: ignore[arg-type]

    assert "Действующие предупреждения: 0/5" in message.answers[0]


async def test_me_works_on_database_without_manual_tables(tmp_path) -> None:
    """Недоступность каталогов seen_users и punishments не ломает `/me`."""
    from app.db.database import connect, init_db

    conn = await connect(tmp_path / "old.db")
    try:
        await init_db(conn)
        await conn.execute("DROP TABLE seen_users")
        await conn.execute("DROP TABLE punishments")
        await conn.commit()
        old_repos = Repositories.from_connection(conn)
        message = FakeMessage()

        await cmd_me(message, args(None), FakeBot(), old_repos, Access.ALL)  # type: ignore[arg-type]

        assert f"В чате с: {ru.STATUS_UNKNOWN}" in message.answers[0]
        assert f"Действующие ограничения: {ru.STATUS_PUNISHMENTS_UNKNOWN}" in message.answers[0]
    finally:
        await conn.close()
