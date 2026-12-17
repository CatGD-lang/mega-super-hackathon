"""Жалобы участников /report: защита, кулдаун, дубли и карточка для админов."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject

from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.commands import Access, get_spec
from app.db.repositories import Repositories
from app.handlers.reports import cmd_report
from app.keyboards import admin as review_keys
from app.services import reports
from app.services.actions import ActionKind
from app.services.moderation import ModerationService
from app.services.review import ReviewQueue
from app.services.staff import MODERATOR, StaffRepository
from app.texts import ru

CHAT_ID = -1001234567890
REPORTER = 10
AUTHOR = 5
BOT_ID = 999


class FakeMessage:
    def __init__(
        self,
        text: str = "/report",
        *,
        reply_user: SimpleNamespace | None = None,
        reply_id: int = 40,
        reply_sender_chat: SimpleNamespace | None = None,
        reply_text: str = "купи подписчиков",
        reporter: int = REPORTER,
        chat_type: str = "supergroup",
        message_id: int = 100,
    ) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Чат")
        self.from_user = SimpleNamespace(id=reporter)
        self.sender_chat = None
        self.text = text
        self.message_id = message_id
        self.reply_to_message = (
            SimpleNamespace(
                from_user=reply_user,
                message_id=reply_id,
                forum_topic_created=None,
                sender_chat=reply_sender_chat,
                text=reply_text,
            )
            if reply_user is not None or reply_sender_chat is not None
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
    def __init__(self, *, admins: tuple[int, ...] = ()) -> None:
        self.id = BOT_ID
        self.admins = set(admins)
        self.deleted: list[tuple[int, int]] = []
        self.delete_error: Exception | None = None

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        status = "administrator" if user_id in self.admins else "member"
        return SimpleNamespace(status=status)

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append((chat_id, message_id))
        return True

    async def restrict_chat_member(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("жалоба не должна никого наказывать")

    ban_chat_member = restrict_chat_member


class FakeExecutor:
    def __init__(self) -> None:
        self.actions: list[Any] = []
        self.fail = False

    async def execute(self, action: Any) -> None:
        if self.fail and action.keyboard:
            raise RuntimeError("telegram недоступен")
        self.actions.append(action)

    @property
    def cards(self) -> list[Any]:
        return [a for a in self.actions if a.keyboard]

    @property
    def notices(self) -> list[Any]:
        return [a for a in self.actions if not a.keyboard]


def moderation() -> SimpleNamespace:
    return SimpleNamespace(executor=FakeExecutor(), review=ReviewQueue())


def user(user_id: int = AUTHOR, *, is_bot: bool = False) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username="bob", full_name="Боб", is_bot=is_bot)


async def run(
    message: FakeMessage,
    db: aiosqlite.Connection,
    bot: FakeBot,
    mod: SimpleNamespace,
    *,
    access: Access | None = Access.ALL,
) -> None:
    command = CommandObject(args=message.args)
    await cmd_report(message, command, bot, Repositories.from_connection(db), db, mod, access)


def notice_text(mod: SimpleNamespace) -> str:
    [notice] = mod.executor.notices
    return notice.text


# --- реестр ------------------------------------------------------------------


def test_report_is_registered_for_everyone() -> None:
    spec = get_spec("report")

    assert spec.implemented
    assert spec.access is Access.ALL


# --- успешная жалоба ---------------------------------------------------------


async def test_report_sends_review_card_and_punishes_nobody(db: aiosqlite.Connection) -> None:
    mod, bot = moderation(), FakeBot()
    message = FakeMessage("/report спам <b>", reply_user=user())

    await run(message, db, bot, mod)

    [card] = mod.executor.cards
    assert card.kind is ActionKind.NOTIFY_ADMINS
    assert card.chat_id == CHAT_ID and card.user_id == AUTHOR and card.message_id == 40
    assert "спам &lt;b&gt;" in card.text and "купи подписчиков" in card.text
    assert "https://t.me/c/1234567890/40" in card.text

    repos = Repositories.from_connection(db)
    [event] = await repos.events.recent(chat_id=CHAT_ID)
    assert (event.verdict, event.action, event.user_id) == ("review", "report", AUTHOR)
    assert card.keyboard == review_keys.review_keyboard(event.id)
    assert mod.review.get(event.id) is not None
    assert await repos.punishments.list_for_user(CHAT_ID, AUTHOR) == []
    assert notice_text(mod) == ru.REPORT_ACCEPTED
    assert bot.deleted == [(CHAT_ID, 100)]


async def test_report_without_delete_rights_still_answers(db: aiosqlite.Connection) -> None:
    mod, bot = moderation(), FakeBot()
    bot.delete_error = TelegramBadRequest(method=None, message="not enough rights")  # type: ignore[arg-type]

    await run(FakeMessage(reply_user=user()), db, bot, mod)

    assert notice_text(mod) == ru.REPORT_ACCEPTED
    assert len(mod.executor.cards) == 1


async def test_review_card_is_resolvable_by_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    mod = moderation()
    await run(FakeMessage(reply_user=user()), db, FakeBot(), mod)
    [event] = await repos.events.recent(chat_id=CHAT_ID)
    service = ModerationService(
        create_manager(load_ruleset()), repos, executor=mod.executor, review=mod.review
    )

    resolution = await service.resolve_review(event.id, review_keys.WARN, moderator_id=1)

    assert resolution is not None
    assert await repos.warnings.count_active(CHAT_ID, AUTHOR) == 1


# --- защита ------------------------------------------------------------------


async def test_private_chat_rejected(db: aiosqlite.Connection) -> None:
    mod = moderation()
    message = FakeMessage(reply_user=user(), chat_type="private")

    await run(message, db, FakeBot(), mod)

    assert message.answers == [ru.GROUP_ONLY]
    assert mod.executor.actions == []


async def test_needs_reply(db: aiosqlite.Connection) -> None:
    mod = moderation()

    await run(FakeMessage("/report"), db, FakeBot(), mod)

    assert notice_text(mod) == ru.REPORT_NEED_REPLY


@pytest.mark.parametrize(
    ("kwargs", "expected", "admins"),
    [
        ({"reply_user": user(REPORTER)}, ru.REPORT_SELF, ()),
        ({"reply_user": user(BOT_ID)}, ru.REPORT_BOT, ()),
        ({"reply_user": user(77, is_bot=True)}, ru.REPORT_BOT, ()),
        ({"reply_user": user(AUTHOR)}, ru.REPORT_STAFF, (AUTHOR,)),
        (
            {"reply_user": user(1), "reply_sender_chat": SimpleNamespace(id=CHAT_ID)},
            ru.REPORT_STAFF,
            (),
        ),
        (
            {"reply_user": user(1), "reply_sender_chat": SimpleNamespace(id=-100777)},
            ru.REPORT_NO_AUTHOR,
            (),
        ),
    ],
    ids=["self", "bot", "other-bot", "admin", "anonymous-admin", "channel"],
)
async def test_forbidden_targets_do_not_burn_the_slot(
    db: aiosqlite.Connection, kwargs: dict[str, Any], expected: str, admins: tuple[int, ...]
) -> None:
    mod = moderation()

    await run(FakeMessage(**kwargs), db, FakeBot(admins=admins), mod)

    assert notice_text(mod) == expected
    assert mod.executor.cards == []
    assert await reports.ReportRepository(db).count(CHAT_ID) == 0


async def test_cannot_report_staff_member(db: aiosqlite.Connection) -> None:
    await StaffRepository(db).set_role(CHAT_ID, AUTHOR, MODERATOR)
    mod = moderation()

    await run(FakeMessage(reply_user=user()), db, FakeBot(), mod)

    assert notice_text(mod) == ru.REPORT_STAFF
    assert mod.executor.cards == []


async def test_staff_role_in_other_chat_does_not_protect(db: aiosqlite.Connection) -> None:
    await StaffRepository(db).set_role(-100999, AUTHOR, MODERATOR)
    mod = moderation()

    await run(FakeMessage(reply_user=user()), db, FakeBot(), mod)

    assert len(mod.executor.cards) == 1


# --- кулдаун и дубли ---------------------------------------------------------


async def test_cooldown_per_reporter(db: aiosqlite.Connection) -> None:
    mod, bot = moderation(), FakeBot()
    await run(FakeMessage(reply_user=user(), reply_id=40), db, bot, mod)
    mod.executor.actions.clear()

    await run(FakeMessage(reply_user=user(), reply_id=41), db, bot, mod)

    assert mod.executor.cards == []
    text = notice_text(mod)
    assert text.startswith("Следующую жалобу можно отправить через ")
    assert "5 с" not in text and "с." in text
    assert await reports.ReportRepository(db).count(CHAT_ID) == 1


async def test_cooldown_does_not_block_other_reporters(db: aiosqlite.Connection) -> None:
    mod, bot = moderation(), FakeBot()
    await run(FakeMessage(reply_user=user(), reply_id=40), db, bot, mod)

    await run(FakeMessage(reply_user=user(), reply_id=41, reporter=11), db, bot, mod)

    assert len(mod.executor.cards) == 2


async def test_duplicate_complaint_collapses(db: aiosqlite.Connection) -> None:
    mod, bot = moderation(), FakeBot()
    await run(FakeMessage(reply_user=user(), reply_id=40), db, bot, mod)
    mod.executor.actions.clear()

    await run(FakeMessage(reply_user=user(), reply_id=40, reporter=11), db, bot, mod)

    assert mod.executor.cards == []
    assert notice_text(mod) == ru.REPORT_DUPLICATE
    assert len(await Repositories.from_connection(db).events.recent(chat_id=CHAT_ID)) == 1


async def test_same_message_id_in_other_chat_is_not_duplicate(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    first = await reports.submit_report(
        repos, db, chat_id=-1, chat_title=None, message_id=40, reporter_id=1, target_id=5, now=1000
    )
    second = await reports.submit_report(
        repos, db, chat_id=-2, chat_title=None, message_id=40, reporter_id=2, target_id=5, now=1000
    )

    assert (first.status, second.status) == (reports.OK, reports.OK)


async def test_cooldown_expires(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)

    def submit(message_id: int, now: int) -> Any:
        return reports.submit_report(
            repos,
            db,
            chat_id=CHAT_ID,
            chat_title=None,
            message_id=message_id,
            reporter_id=REPORTER,
            target_id=AUTHOR,
            now=now,
        )

    assert (await submit(1, 1000)).status == reports.OK
    early = await submit(2, 1000 + reports.REPORT_COOLDOWN - 10)
    assert (early.status, early.retry_after) == (reports.COOLDOWN, 10)
    assert (await submit(2, 1000 + reports.REPORT_COOLDOWN + 1)).status == reports.OK


async def test_failed_delivery_releases_the_slot(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    executor = FakeExecutor()
    executor.fail = True
    kwargs: dict[str, Any] = dict(
        chat_id=CHAT_ID, chat_title=None, message_id=40, reporter_id=REPORTER, target_id=AUTHOR
    )

    with pytest.raises(RuntimeError):
        await reports.submit_report(repos, db, executor=executor, **kwargs)
    assert await reports.ReportRepository(db).count(CHAT_ID) == 0

    executor.fail = False
    result = await reports.submit_report(repos, db, executor=executor, **kwargs)
    assert result.status == reports.OK
