"""Очередь проверки, карточка случая, экспорт и тексты инцидентов на фейках."""

from __future__ import annotations

import csv
import io
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import aiosqlite
import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Chat, Message, Update, User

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
from app.db.pg.moderation import PgStore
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
from app.db.sqlite_store import SqliteStore
from app.handlers import commands
from app.handlers.queue import cmd_case, cmd_export, cmd_queue
from app.middlewares.context import ContextMiddleware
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
from app.utils.settings import Settings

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
        # Seed with the old schema, not with the runtime repository for 027+.
        async with conn.execute(
            "INSERT INTO events(chat_id, user_id, verdict, created_at) VALUES (?, ?, 'review', ?)",
            (CHAT_ID, USER, NOW),
        ) as cur:
            event_id = cur.lastrowid
        await conn.commit()
        applied = await init_db(conn)
        assert "008_incident_texts" in applied
        # Повторный прогон скрипта на уже обновлённой БД безопасен.
        await conn.executescript((MIGRATIONS_DIR / "008_incident_texts.sql").read_text("utf-8"))
        assert await init_db(conn) == []
        assert (await make_repos(conn).events.get(event_id)) is not None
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
    assert f"№ {event_id}" in message.answers[-1]

    denied = FakeMessage()
    await cmd_queue(denied, bot, repos, command(), access=Access.ALL)  # type: ignore[arg-type]
    assert denied.answers == [ru.ADMIN_ONLY]

    empty = FakeMessage(chat_id=OTHER_CHAT)
    await cmd_queue(empty, bot, repos, command(), access=Access.MODERATOR)  # type: ignore[arg-type]
    assert empty.answers == [tx.QUEUE_EMPTY]


async def test_queue_handler_with_sqlite_store_context(db: aiosqlite.Connection) -> None:
    store = SqliteStore(db)
    event_id = await add_event(store)
    message = FakeMessage()
    await cmd_queue(message, FakeBot(), store, command(), access=Access.AUDITOR)
    assert f"№ {event_id}" in message.answers[-1]


class FakePgConnection:
    """Заглушка asyncpg: нет SQLite-соединения, присланные запросы проверяются."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.event = {
            "id": 71,
            "chat_id": CHAT_ID,
            "message_id": 10,
            "user_id": None,
            "verdict": "review",
            "score": 40,
            "findings_json": "[]",
            "action": "notify_admins",
            "rule_id": None,
            "created_at": int(time.time()),
        }

    async def fetchval(self, query: str, *args: Any) -> int | None:
        self.calls.append((query, args))
        if "FROM settings" in query:
            return None
        assert "FROM events WHERE chat_id = $1 AND verdict" in query
        return int(args == (CHAT_ID,))

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((query, args))
        if "WHERE id = $1 AND chat_id = $2" in query:
            return [self.event] if args == (self.event["id"], CHAT_ID) else []
        assert "WHERE chat_id = $1" in query
        return [self.event] if args[0] == CHAT_ID else []

    async def fetchrow(self, query: str, *args: Any) -> dict[str, str]:
        self.calls.append((query, args))
        assert "FROM incident_texts" in query
        assert args[:2] == (self.event["id"], CHAT_ID)
        return {"text": "<спам>"}


async def test_pg_queue_commands_use_same_backend_and_only_dm_sensitive_data() -> None:
    conn = FakePgConnection()
    repos = PgStore(conn)
    bot = FakeBot()
    denied = FakeMessage()
    await cmd_queue(denied, bot, repos, command(), access=Access.ALL)
    await cmd_case(denied, bot, repos, command("71"), access=Access.ALL)
    await cmd_export(denied, bot, repos, command(), access=Access.AUDITOR)
    assert denied.answers == [ru.ADMIN_ONLY] * 3
    assert not conn.calls

    message = FakeMessage()
    await cmd_queue(message, bot, repos, command("2"), access=Access.AUDITOR)
    await cmd_case(message, bot, repos, command("#71"), access=Access.AUDITOR)
    await cmd_export(message, bot, repos, command(), access=Access.ADMIN)
    assert "№ 71" in message.answers[0]
    assert "<спам>" not in message.answers[1]
    assert tx.CASE_READ_ONLY in message.answers[1]
    assert tx.CASE_TEXT_IN_DM in message.answers[1]
    assert bot.sent[0][0] == CALLER and "&lt;спам&gt;" in bot.sent[0][1]
    assert message.answers[2] == tx.EXPORT_SENT
    chat_id, document, _ = bot.documents[0]
    assert chat_id == CALLER
    rows = list(csv.reader(io.StringIO(document.data.decode("utf-8-sig"))))
    assert rows[1][1] == "71"

    foreign = FakeMessage(chat_id=OTHER_CHAT)
    await cmd_case(foreign, bot, repos, command("71"), access=Access.ADMIN)
    assert foreign.answers == [tx.CASE_NOT_FOUND.format(id=71)]
    assert len(bot.sent) == 1


async def test_dispatcher_routes_pg_queue_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(bot_token="123456789:" + "A" * 35, allowed_chat_ids=())
    conn = FakePgConnection()
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(ContextMiddleware(settings=settings, store=PgStore(conn)))
    dispatcher.include_router(commands.build_router())
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(
        Bot, "get_chat_member", AsyncMock(return_value=SimpleNamespace(status="administrator"))
    )
    update = Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=datetime.now(UTC),
            chat=Chat(id=CHAT_ID, type="supergroup"),
            from_user=User(id=CALLER, is_bot=False, first_name="Тест"),
            text="/queue",
        ),
    )
    async with Bot(settings.bot_token).context() as bot:
        await dispatcher.feed_update(bot, update)
    assert answer.await_count == 1
    assert "№ 71" in answer.await_args.args[0]
    assert [args for _, args in conn.calls] == [(CHAT_ID,), (CHAT_ID, 10, 0)]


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
    assert f"Запись № {event_id}" in public
    assert "купи" not in public  # текст нарушения в группу не повторяется
    assert "запрет писать" in public and "предупреждение" in public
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


async def test_case_long_private_card_fits_telegram_limit(db: aiosqlite.Connection) -> None:
    repos = make_repos(db)
    reason = "Причина <&> " + "🚩" * 148
    event_id = await repos.events.add(
        CHAT_ID,
        verdict="review",
        user_id=USER,
        message_id=10,
        score=40,
        findings=[{"rule_id": "custom.reason", "title": reason}],
        action="delete+ban+notify_admins+send_help",
    )
    await repos.seen_users.touch(CHAT_ID, USER, full_name="Имя <&> " + "😀" * 72)
    text = "Текст <&> " + "😀" * (TEXT_LIMIT - len("Текст <&> "))
    await IncidentTextStore(db).save(event_id, CHAT_ID, text)
    for kind in ("mute", "ban"):
        await repos.punishments.add(CHAT_ID, USER, kind, source="manual", reason=reason)
    bot = FakeBot()
    message = FakeMessage()

    await cmd_case(message, bot, repos, command(str(event_id)), access=Access.AUDITOR)  # type: ignore[arg-type]

    ((recipient, private),) = bot.sent
    assert recipient == CALLER
    card = ElementTree.fromstring(f"<card>{private}</card>")
    plain = "".join(card.itertext())
    assert len(plain.encode("utf-16-le")) // 2 <= 4096
    excerpt = card.findtext("blockquote")
    assert excerpt and excerpt.startswith("Текст <&> ") and excerpt.endswith("…")
    assert text.startswith(excerpt[:-1])
    assert tx.CASE_HISTORY_TITLE in private and tx.CASE_READ_ONLY in private
    assert tx.CASE_TEXT_IN_DM in message.answers[-1] and "Текст &lt;" not in message.answers[-1]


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


@pytest.mark.parametrize(
    ("handler", "argument", "expected"),
    [
        (cmd_queue, "²", tx.QUEUE_BAD_PAGE),
        (cmd_case, "#²", tx.CASE_USAGE),
        (cmd_export, "²", tx.EXPORT_USAGE.format(max_days=90)),
    ],
)
async def test_queue_commands_reject_non_decimal_digits(
    db: aiosqlite.Connection, handler: Any, argument: str, expected: str
) -> None:
    bot = FakeBot()
    message = FakeMessage()

    await handler(message, bot, make_repos(db), command(argument), access=Access.ADMIN)

    assert message.answers == [expected]
    assert not bot.sent and not bot.documents


def test_parse_period() -> None:
    assert parse_period(None) == 7 * DAY
    assert parse_period("7d") == 7 * DAY
    assert parse_period("14") == 14 * DAY
    assert parse_period("١٤") == 14 * DAY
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
