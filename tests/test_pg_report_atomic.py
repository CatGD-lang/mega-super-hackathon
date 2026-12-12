"""Граница транзакции PG-жалобы: реальные фасеты на соединении-фейке без DSN."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.filters import CommandObject

from app.commands import Access
from app.db.pg.moderation import PgStore
from app.db.pg.reports import PgReportStore
from app.db.pg.staff import PgStaffStore
from app.handlers.reports import cmd_report
from app.services import reports
from app.services.actions import ActionKind, ModerationAction
from app.services.review import ReviewQueue
from app.services.staff import AUDITOR, MODERATOR
from app.texts import ru
from tests.test_reports import FakeBot, FakeMessage, moderation, user

CHAT, MESSAGE, REPORTER, TARGET, BOT = -100, 40, 10, 5, 123
NOW, REPORT, EVENT, ORG = 1000, 13, 37, 41


class FakePg:
    def __init__(self) -> None:
        self.leased = False
        self.pending: list[str] | None = None
        self.committed: list[str] = []
        self.trace: list[str] = []
        self.roles: dict[tuple[int, int], str] = {}
        self.fail_at: str | None = None
        self.rejected: str | None = None

    @property
    def rejection(self) -> str | None:
        return reports.DUPLICATE if "claim" in self.committed else self.rejected

    def is_in_transaction(self) -> bool:
        return self.pending is not None

    @asynccontextmanager
    async def transaction(self, *, isolation: str | None = None) -> AsyncIterator[None]:
        assert self.leased
        if self.pending is not None:
            assert isolation is None
            self.trace.append("savepoint")
            start = len(self.pending)
            try:
                yield
            except BaseException:
                del self.pending[start:]
                self.trace.append("rollback savepoint")
                raise
            else:
                self.trace.append("release savepoint")
            return
        assert isolation == "read_committed"
        self.trace.append("begin")
        self.pending = []
        try:
            yield
            if self.fail_at == "commit":
                raise RuntimeError("commit")
            self.committed.extend(self.pending)
            self.trace.append("commit")
        except BaseException:
            self.trace.append("rollback")
            raise
        finally:
            self.pending = None

    def _step(self, name: str, *, writes: bool = False) -> None:
        assert self.leased and self.pending is not None
        self.trace.append(name)
        if self.fail_at == name:
            raise RuntimeError(name)
        if writes:
            self.pending.append(name)

    async def execute(self, sql: str, *args: Any) -> str:
        if "pg_advisory_xact_lock" in sql:
            assert args == ("shield:reports:", CHAT, REPORTER)
            self._step("lock")
            return "SELECT 1"
        assert "UPDATE reports SET event_id" in sql
        assert args == (EVENT, REPORT)
        if self.fail_at == "missing report":
            return "UPDATE 0"
        self._step("attach", writes=True)
        return "UPDATE 1"

    async def fetchval(self, sql: str, *args: Any) -> int | str | None:
        if "SELECT role FROM staff" in sql:
            assert self.leased and not self.is_in_transaction()
            self.trace.append("staff")
            return self.roles.get(args)
        if "INSERT INTO reports" in sql:
            assert args == (CHAT, MESSAGE, REPORTER, TARGET, NOW, NOW - reports.REPORT_COOLDOWN)
            self._step("claim", writes=self.rejection is None)
            return REPORT if self.rejection is None else None
        if "SELECT 1 FROM reports" in sql:
            self._step("duplicate?")
            return 1 if self.rejection == reports.DUPLICATE else None
        if "SELECT MAX(created_at)" in sql:
            self._step("cooldown?")
            return NOW - 5
        raise AssertionError(sql)

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        if "INSERT INTO events" in sql:
            assert "bot_id" in sql and "RETURNING id, org_id" in sql
            chat, message, user, verdict, score, findings, action, rule, bot, now = args
            assert (chat, message, user, bot, now) == (CHAT, MESSAGE, TARGET, BOT, NOW)
            assert (verdict, score, action, rule) == ("review", 0, "report", reports.REPORT_RULE_ID)
            assert json.loads(findings)[0]["rule_id"] == reports.REPORT_RULE_ID
            self._step("event", writes=True)
            return {"id": EVENT, "org_id": ORG}
        if "INSERT INTO chat_counters" in sql:
            assert args == (CHAT, ORG, 1, 0, 1, 0, 0, 0, 0, NOW, NOW)
            self._step("bump", writes=True)
            return dict(chat_id=CHAT, org_id=ORG, events_total=1, reviews_open=1, last_event_at=NOW)
        assert "INSERT INTO chats" in sql and args == (CHAT, "Чат", NOW)
        self._step("chat", writes=True)
        return dict(
            chat_id=CHAT,
            title="Чат",
            enabled=True,
            mode="review",
            review_threshold=30,
            block_threshold=70,
            max_warnings=3,
            mute_duration=60,
            ban_duration=60,
            log_channel_id=-200,
            first_message_action="review",
            edit_policy="review",
            created_at=NOW,
            updated_at=NOW,
        )


class FakePool:
    def __init__(self, conn: FakePg) -> None:
        self.conn = conn

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[FakePg]:
        assert not self.conn.leased, "пул из одного соединения нельзя занять повторно"
        self.conn.leased = True
        try:
            yield self.conn
        finally:
            self.conn.leased = False


async def submit(
    pg: FakePg, *, notify_fails: bool = False, review: ReviewQueue | None = None
) -> reports.ReportResult:
    class Executor:
        async def execute(self, action: ModerationAction) -> None:
            assert not pg.leased and not pg.is_in_transaction()
            assert pg.committed == ["claim", "chat", "event", "bump", "attach"]
            assert action.kind == ActionKind.NOTIFY_ADMINS and action.log_channel_id == -200
            pg.trace.append("notify")
            if notify_fails:
                raise RuntimeError("notify")

    pool = FakePool(pg)
    return await reports.submit_report(
        PgStore(pool),
        None,
        chat_id=CHAT,
        chat_title="Чат",
        message_id=MESSAGE,
        reporter_id=REPORTER,
        target_id=TARGET,
        bot_id=BOT,
        now=NOW,
        store=PgReportStore(pool),
        executor=Executor(),
        review=review,
    )


async def test_pg_report_commits_once_before_notify() -> None:
    pg = FakePg()
    review = ReviewQueue()
    assert await submit(pg, review=review) == reports.ReportResult(reports.OK, EVENT)
    assert pg.trace == [
        "begin",
        "lock",
        "claim",
        "chat",
        "savepoint",
        "event",
        "bump",
        "release savepoint",
        "attach",
        "commit",
        "notify",
    ]
    assert review.get(EVENT) is not None
    assert await submit(pg) == reports.ReportResult(reports.DUPLICATE)
    assert pg.trace.count("event") == pg.trace.count("bump") == pg.trace.count("notify") == 1


async def test_report_command_uses_atomic_store_without_sqlite(monkeypatch) -> None:
    monkeypatch.setattr(reports, "time", SimpleNamespace(time=lambda: NOW))
    pg = FakePg()
    pool = FakePool(pg)
    bot, mod = FakeBot(), moderation()
    bot.id = BOT

    def message() -> FakeMessage:
        msg = FakeMessage(reply_user=user(TARGET), reply_id=MESSAGE, reporter=REPORTER)
        msg.chat.id = CHAT
        return msg

    kwargs = dict(
        command=CommandObject(args="спам"),
        bot=bot,
        repos=PgStore(pool),
        moderation=mod,
        access=Access.ALL,
        report_store=PgReportStore(pool),
        staff_store=PgStaffStore(pool),
    )
    msg = message()
    await cmd_report(msg, **kwargs)

    assert pg.committed == ["claim", "chat", "event", "bump", "attach"]
    assert mod.review.get(EVENT) is not None
    assert [action.text for action in mod.executor.notices] == [ru.REPORT_ACCEPTED]
    assert bot.deleted == [(CHAT, msg.message_id)]
    assert len(mod.executor.cards) == 1

    await cmd_report(message(), **kwargs)

    assert pg.committed == ["claim", "chat", "event", "bump", "attach"]
    assert mod.executor.notices[-1].text == ru.REPORT_DUPLICATE
    assert len(mod.executor.cards) == 1


@pytest.mark.parametrize("role, from_repos", [(MODERATOR, False), (AUDITOR, True)])
async def test_report_command_rejects_staff_before_claim(role: str, from_repos: bool) -> None:
    pg = FakePg()
    pool = FakePool(pg)
    staff = PgStaffStore(pool)
    pg.roles[CHAT, TARGET] = role
    bot, mod = FakeBot(), moderation()
    msg = FakeMessage(reply_user=user(TARGET))
    msg.chat.id = CHAT

    await cmd_report(
        msg,
        CommandObject(),
        bot,
        SimpleNamespace(staff=staff) if from_repos else PgStore(pool),
        moderation=mod,
        access=Access.ALL,
        report_store=PgReportStore(pool),
        staff_store=None if from_repos else staff,
    )

    assert pg.trace == ["staff"]
    assert not pg.committed and not mod.executor.cards and not bot.deleted
    assert [action.text for action in mod.executor.notices] == [ru.REPORT_STAFF]


@pytest.mark.parametrize("status, retry_after", [(reports.DUPLICATE, 0), (reports.COOLDOWN, 55)])
async def test_pg_report_repeat_skips_event_and_notify(status: str, retry_after: int) -> None:
    pg = FakePg()
    pg.rejected = status
    assert await submit(pg) == reports.ReportResult(status, retry_after=retry_after)
    assert pg.trace == ["begin", "lock", "claim", "duplicate?"] + (
        ["cooldown?", "commit"] if status == reports.COOLDOWN else ["commit"]
    )
    assert not pg.committed


@pytest.mark.parametrize("failure", ["event", "bump", "attach", "missing report", "commit"])
async def test_pg_report_rolls_back_and_can_be_retried(failure: str) -> None:
    pg = FakePg()
    pg.fail_at = failure
    review = ReviewQueue()
    with pytest.raises(RuntimeError, match="связать" if failure == "missing report" else failure):
        await submit(pg, review=review)
    assert pg.trace[-1] == "rollback"
    if failure in {"event", "bump"}:
        assert pg.trace[-2] == "rollback savepoint"
    else:
        assert "bump" in pg.trace and "release savepoint" in pg.trace
    assert not pg.committed and "notify" not in pg.trace and review.get(EVENT) is None

    pg.fail_at = None
    assert await submit(pg) == reports.ReportResult(reports.OK, EVENT)


async def test_pg_report_notify_failure_does_not_release_committed_report() -> None:
    pg = FakePg()
    with pytest.raises(RuntimeError, match="notify"):
        await submit(pg, notify_fails=True)
    assert pg.committed == ["claim", "chat", "event", "bump", "attach"]
    assert await submit(pg) == reports.ReportResult(reports.DUPLICATE)
    assert pg.trace.count("event") == pg.trace.count("notify") == 1


async def test_pg_report_rejects_an_outer_transaction() -> None:
    pg = FakePg()
    pg.pending = []
    with pytest.raises(RuntimeError, match="вне транзакции"):
        await submit(pg)
    assert not pg.trace
