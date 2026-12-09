"""Очередь проверки, карточка случая, экспорт и тексты инцидентов на фейках."""

from __future__ import annotations

import csv
import io
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from aiogram.exceptions import TelegramForbiddenError

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    Verdict,
    VerdictAction,
    aggregate,
)
from app.analysis.manager import AnalysisContext
from app.commands import Access, get_spec
from app.db.database import MIGRATIONS_DIR, connect, init_db
from app.db.repositories import (
    ChatRepository,
    EventRepository,
    FilterRepository,
    ImmunityRepository,
    PunishmentRepository,
    SeenUsersRepository,
    SettingsRepository,
    WarningRepository,
    WhitelistRepository,
)
from app.handlers.queue import cmd_case, cmd_export, cmd_queue
from app.services import queue as queue_service
from app.services.moderation import ModerationRequest, ModerationService
from app.services.queue import (
    DAY,
    RETENTION_SETTING,
    TEXT_LIMIT,
    IncidentTextStore,
    PeriodError,
    QueueService,
    parse_period,
    record_incident_text,
    should_store_text,
)
from app.texts import queue as tx
from app.texts import ru

CHAT_ID = -1001
OTHER_CHAT = -1002
USER = 5
CALLER = 1
NOW = 2_000_000_000


def make_repos(conn: aiosqlite.Connection) -> Any:
    """Только те репозитории, что нужны очереди и конвейеру (без чужих фаз)."""
    return SimpleNamespace(
        chats=ChatRepository(conn),
        filters=FilterRepository(conn),
        whitelist=WhitelistRepository(conn),
        warnings=WarningRepository(conn),
        events=EventRepository(conn),
        settings=SettingsRepository(conn),
        seen_users=SeenUsersRepository(conn),
        punishments=PunishmentRepository(conn),
        immunities=ImmunityRepository(conn),
    )


def finding(rule_id: str = "spam.ads", score: int = 40) -> Finding:
    return Finding(
        rule_id=rule_id,
        title="Реклама",
        category=Category.SPAM,
        severity=Severity.MEDIUM,
        score=score,
        action_hint=ActionHint.CONTRIBUTE,
        detector="test",
    )


def verdict(action: VerdictAction, *findings: Finding, no_punish: bool = False) -> Verdict:
    score = max((item.score for item in findings), default=0)
    return Verdict(score=score, action=action, findings=tuple(findings), no_punish=no_punish)


async def add_event(
    repos: Any,
    *,
    chat_id: int = CHAT_ID,
    verdict_name: str = "review",
    action: str = "notify_admins",
    user_id: int | None = USER,
    created_at: int = NOW,
    score: int = 40,
) -> int:
    return await repos.events.add(
        chat_id,
        verdict=verdict_name,
        user_id=user_id,
        message_id=10,
        score=score,
        findings=[
            {
                "rule_id": "spam.ads",
                "title": "Реклама",
                "category": "SPAM",
                "severity": "MEDIUM",
                "score": score,
            }
        ],
        action=action,
        rule_id="spam.ads",
        now=created_at,
    )


class FakeBot:
    """Telegram-фейк: роли участников, личка и отправка файлов."""

    def __init__(self, *, dm_blocked: bool = False) -> None:
        self.id = 999
        self.statuses: dict[int, str] = {}
        self.dm_blocked = dm_blocked
        self.sent: list[tuple[int, str]] = []
        self.documents: list[tuple[int, Any, str | None]] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        return SimpleNamespace(status=self.statuses.get(user_id, "member"))

    def _check_dm(self) -> None:
        if self.dm_blocked:
            raise TelegramForbiddenError(method=None, message="bot can't initiate conversation")  # type: ignore[arg-type]

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self._check_dm()
        self.sent.append((chat_id, text))

    async def send_document(self, chat_id: int, document: Any, **kwargs: Any) -> None:
        self._check_dm()
        self.documents.append((chat_id, document, kwargs.get("caption")))


class FakeMessage:
    def __init__(self, *, chat_id: int = CHAT_ID, user_id: int = CALLER) -> None:
        self.chat = SimpleNamespace(id=chat_id, type="supergroup")
        self.from_user = SimpleNamespace(id=user_id)
        self.sender_chat = None
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append(text)


def command(args: str | None = None) -> Any:
    return SimpleNamespace(args=args)


# --- миграция ---------------------------------------------------------------------


async def test_migration_idempotent_on_old_db(tmp_path: Path) -> None:
    old_dir = tmp_path / "old_migrations"
    old_dir.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.stem < "008":
            shutil.copy(path, old_dir / path.name)
    conn = await connect(tmp_path / "old.db")
    try:
        await init_db(conn, old_dir)
        repos = make_repos(conn)
        event_id = await add_event(repos)
        applied = await init_db(conn)
        assert "008_incident_texts" in applied
        # Повторный прогон скрипта на уже обновлённой БД безопасен.
        await conn.executescript((MIGRATIONS_DIR / "008_incident_texts.sql").read_text("utf-8"))
        assert await init_db(conn) == []
        assert (await repos.events.get(event_id)) is not None
        store = IncidentTextStore(conn, clock=lambda: NOW)
        assert await store.save(event_id, CHAT_ID, "спам")
        assert await store.get(event_id) == "спам"
    finally:
        await conn.close()


# --- тексты инцидентов -----------------------------------------------------------


async def test_text_truncated_and_empty_not_stored(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    event_id = await add_event(repos)
    store = IncidentTextStore(db, clock=lambda: NOW)
    assert not await store.save(event_id, CHAT_ID, "   ")
    assert await store.get(event_id) is None
    assert await store.save(event_id, CHAT_ID, "я" * (TEXT_LIMIT + 500))
    stored = await store.get(event_id)
    assert stored is not None and len(stored) == TEXT_LIMIT


async def test_expired_texts_purged_on_access(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    old_id = await add_event(repos)
    fresh_id = await add_event(repos)
    store = IncidentTextStore(db, clock=lambda: NOW)
    await store.save(old_id, CHAT_ID, "старый", now=NOW - 31 * DAY)
    await store.save(fresh_id, CHAT_ID, "свежий", now=NOW - 29 * DAY)
    assert await store.get(old_id) is None
    assert await store.get(fresh_id) == "свежий"
    # Срок хранения настраивается ключом settings.
    await repos.settings.set(RETENTION_SETTING, "7")
    assert await store.get(fresh_id) is None


async def test_explicit_retention_overrides_setting(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    event_id = await add_event(repos)
    await repos.settings.set(RETENTION_SETTING, "30")
    store = IncidentTextStore(db, retention_days=1, clock=lambda: NOW)
    await store.save(event_id, CHAT_ID, "текст", now=NOW - 2 * DAY)
    assert await store.purge() == 1
    assert await store.get(event_id) is None


def test_should_store_only_flagged() -> None:
    assert should_store_text(verdict(VerdictAction.REVIEW, finding()))
    assert should_store_text(verdict(VerdictAction.BLOCK, finding(score=90)))
    # Чистое сообщение на проверке по политике первого сообщения — не храним.
    assert not should_store_text(verdict(VerdictAction.REVIEW))
    assert not should_store_text(verdict(VerdictAction.ALLOW, finding(score=5)))
    assert not should_store_text(verdict(VerdictAction.REVIEW, finding(), no_punish=True))


async def test_record_hook_never_fails() -> None:
    flagged = verdict(VerdictAction.REVIEW, finding())
    assert not await record_incident_text(SimpleNamespace(), 1, CHAT_ID, "x", flagged)


class FakeManager:
    """Ядро анализа: заранее заданные находки."""

    def __init__(self, *findings: Finding) -> None:
        self.findings = findings

    async def analyze(self, context: AnalysisContext) -> Verdict:
        return aggregate(self.findings)


async def test_pipeline_stores_flagged_text_only(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    flagged = ModerationService(FakeManager(finding()), repos, clock=lambda: NOW)  # type: ignore[arg-type]
    outcome = await flagged.handle(
        ModerationRequest(chat_id=CHAT_ID, message_id=1, user_id=USER, text="купи подписчиков")
    )
    assert outcome.event_id is not None
    store = IncidentTextStore(db, clock=lambda: NOW)
    assert await store.get(outcome.event_id) == "купи подписчиков"

    clean = ModerationService(FakeManager(), repos, clock=lambda: NOW)  # type: ignore[arg-type]
    first = await clean.handle(
        ModerationRequest(
            chat_id=CHAT_ID, message_id=2, user_id=7, text="привет всем", is_first_message=True
        )
    )
    # Первое сообщение ушло на проверку, но оно чистое: текст не хранится.
    assert first.event_id is not None
    assert await store.get(first.event_id) is None
    async with db.execute("SELECT COUNT(*) FROM incident_texts") as cur:
        row = await cur.fetchone()
    assert row[0] == 1


# --- очередь ---------------------------------------------------------------------


async def test_queue_open_cases_newest_first_and_paged(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    ids = [await add_event(repos, created_at=NOW + index) for index in range(12)]
    await repos.events.mark_action(ids[0], "keep")
    await add_event(repos, verdict_name="block", action="delete+warn")
    await add_event(repos, chat_id=OTHER_CHAT)
    service = QueueService(repos, clock=lambda: NOW)
    first = await service.open_cases(CHAT_ID)
    assert first.total == 11 and first.pages == 2
    assert [event.id for event in first.events] == ids[:0:-1][:10]
    second = await service.open_cases(CHAT_ID, page=5)
    assert second.page == 2 and [event.id for event in second.events] == [ids[1]]


async def test_queue_handler_and_rights(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    event_id = await add_event(repos)
    bot = FakeBot()
    message = FakeMessage()
    await cmd_queue(message, bot, repos, command(), access=Access.AUDITOR)  # type: ignore[arg-type]
    assert f"#{event_id}" in message.answers[-1]

    denied = FakeMessage()
    await cmd_queue(denied, bot, repos, command(), access=Access.ALL)  # type: ignore[arg-type]
    assert denied.answers == [ru.ADMIN_ONLY]

    empty = FakeMessage(chat_id=OTHER_CHAT)
    await cmd_queue(empty, bot, repos, command(), access=Access.MODERATOR)  # type: ignore[arg-type]
    assert empty.answers == [tx.QUEUE_EMPTY]


# --- карточка ----------------------------------------------------------------------


async def test_case_card_history_and_dm_text(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    event_id = await add_event(repos)
    await IncidentTextStore(db).save(event_id, CHAT_ID, "<b>купи</b> подписчиков")
    await repos.punishments.add(CHAT_ID, USER, "mute", source="auto", until=None, reason="спам")
    await repos.warnings.add(CHAT_ID, USER, reason="флуд", ttl_seconds=DAY)
    bot = FakeBot()
    message = FakeMessage()
    await cmd_case(message, bot, repos, command(str(event_id)), access=Access.AUDITOR)  # type: ignore[arg-type]
    public = message.answers[-1]
    assert f"Случай #{event_id}" in public
    assert "купи" not in public  # текст нарушения в группу не повторяется
    assert "мут" in public and "предупреждение" in public
    assert tx.CASE_READ_ONLY in public and tx.CASE_TEXT_IN_DM in public
    assert bot.sent and bot.sent[0][0] == CALLER
    assert "&lt;b&gt;купи&lt;/b&gt;" in bot.sent[0][1]


async def test_case_moderator_not_read_only_and_no_dm(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    event_id = await add_event(repos)
    await IncidentTextStore(db).save(event_id, CHAT_ID, "спам")
    message = FakeMessage()
    bot = FakeBot(dm_blocked=True)
    await cmd_case(message, bot, repos, command(f"#{event_id}"), access=Access.MODERATOR)  # type: ignore[arg-type]
    assert tx.CASE_READ_ONLY not in message.answers[-1]
    assert tx.CASE_TEXT_NO_DM in message.answers[-1]


async def test_case_errors_and_other_chat(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    foreign = await add_event(repos, chat_id=OTHER_CHAT)
    bot = FakeBot()
    message = FakeMessage()
    await cmd_case(message, bot, repos, command(), access=Access.ADMIN)  # type: ignore[arg-type]
    await cmd_case(message, bot, repos, command(str(foreign)), access=Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [tx.CASE_USAGE, tx.CASE_NOT_FOUND.format(id=foreign)]
    denied = FakeMessage()
    await cmd_case(denied, bot, repos, command("1"), access=Access.ALL)  # type: ignore[arg-type]
    assert denied.answers == [ru.ADMIN_ONLY]


# --- экспорт -----------------------------------------------------------------------


def test_parse_period() -> None:
    assert parse_period(None) == 7 * DAY
    assert parse_period("7d") == 7 * DAY
    assert parse_period("14") == 14 * DAY
    assert parse_period("2w") == 14 * DAY
    assert parse_period("90д") == 90 * DAY
    for bad in ("91d", "100", "0", "abc", "13w"):
        with pytest.raises(PeriodError):
            parse_period(bad)


async def test_export_sends_csv_to_dm(db: aiosqlite.Connection) -> None:
    now = int(time.time())
    repos = make_repos(db)
    old = await add_event(repos, created_at=now - 8 * DAY)
    first = await add_event(repos, created_at=now - 2 * DAY)
    second = await add_event(repos, verdict_name="block", action="=cmd", created_at=now - DAY)
    await repos.events.mark_action(first, "ban")
    bot = FakeBot()
    message = FakeMessage()
    await cmd_export(message, bot, repos, command(), access=Access.ADMIN)  # type: ignore[arg-type]
    assert message.answers == [tx.EXPORT_SENT]
    chat_id, document, caption = bot.documents[0]
    assert chat_id == CALLER and caption is not None
    rows = list(csv.reader(io.StringIO(document.data.decode("utf-8-sig"))))
    assert rows[0] == list(tx.EXPORT_HEADER)
    assert [row[1] for row in rows[1:]] == [str(first), str(second)]
    assert str(old) not in [row[1] for row in rows[1:]]
    assert rows[1][7] == tx.STATUS_MANUAL.format(action="ban")
    assert rows[2][6] == "'=cmd"  # защита от формул


async def test_export_no_dm_limits_and_rights(db: aiosqlite.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(queue_service, "EXPORT_ROW_LIMIT", 2)
    now = int(time.time())
    repos = make_repos(db)
    for index in range(3):
        await add_event(repos, created_at=now - index)
    blocked = FakeMessage()
    await cmd_export(blocked, FakeBot(dm_blocked=True), repos, command("1d"), access=Access.ADMIN)  # type: ignore[arg-type]
    assert blocked.answers == [tx.EXPORT_NO_DM]

    service = QueueService(repos, clock=lambda: now)
    result = await service.export(CHAT_ID, period=DAY)
    assert result.truncated and len(result.rows) == 2

    auditor = FakeMessage()
    await cmd_export(auditor, FakeBot(), repos, command(), access=Access.AUDITOR)  # type: ignore[arg-type]
    assert auditor.answers == [ru.ADMIN_ONLY]

    bad = FakeMessage()
    await cmd_export(bad, FakeBot(), repos, command("120d"), access=Access.ADMIN)  # type: ignore[arg-type]
    assert bad.answers == [tx.EXPORT_TOO_LONG.format(max_days=90)]


def test_registry_rights() -> None:
    assert get_spec("queue").implemented and get_spec("queue").access is Access.AUDITOR
    assert get_spec("case").access is Access.AUDITOR
    assert get_spec("export").access is Access.ADMIN
