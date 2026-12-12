"""Порт ``incident_texts`` в реальном ``ModerationService`` + совместимость.

Проверяем ровно то, что обещает врезка:

* при явном порте ``_record`` пишет текст только через него, а не через старый
  SQLite-хелпер ``app.services.queue``;
* чистые сообщения до порта не доходят (условия хранения не расширены);
* сбой порта логируется без текста сообщения и не срывает санкцию/событие;
* старые SQLite-сервисы без порта по-прежнему пишут через прежний helper
  (регресс);
* PG-подобная сборка с портом вообще не трогает ``repos.events.conn``.
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
import pytest

from app.analysis.base import (
    ActionHint,
    Category,
    Finding,
    Severity,
    Verdict,
    VerdictAction,
)
from app.analysis.manager import create_manager
from app.analysis.rules import load_ruleset
from app.db.incident_text_store import IncidentTextFacet
from app.db.repositories import Repositories
from app.services.moderation import ModerationRequest, ModerationService

RULESET = load_ruleset()
MANAGER = create_manager(RULESET)

CLEAN_TEXT = "Привет! Как дела?"
REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"

CHAT_ID = -100123
USER_ID = 7
NOW = 2_000_000_000


class RecordingPort:
    """Фасет-шпион: запоминает вызовы ``save`` и умеет падать по команде."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int, str, int | None]] = []
        self.fail = False
        self.fail_message = "нет соединения с хранилищем текстов"

    async def save(self, event_id: int, chat_id: int, text: str, *, now: int | None = None) -> bool:
        self.calls.append((event_id, chat_id, text, now))
        if self.fail:
            raise RuntimeError(self.fail_message)
        return True

    async def get(self, event_id: int, *, now: int | None = None) -> str | None:
        return None

    async def purge(self, *, now: int | None = None) -> int:
        return 0

    async def retention(self) -> int:
        return 30 * 86400


class RecordingExecutor:
    def __init__(self) -> None:
        self.actions: list[Any] = []

    async def execute(self, action: Any) -> None:
        self.actions.append(action)


def build_service(
    db: aiosqlite.Connection,
    *,
    port: Any = None,
    executor: RecordingExecutor | None = None,
) -> tuple[ModerationService, Repositories]:
    repos = Repositories.from_connection(db)
    service = ModerationService(
        MANAGER,
        repos,
        executor=executor,
        clock=lambda: NOW,
        incident_texts=port,
    )
    return service, repos


def make_request(text: str) -> ModerationRequest:
    return ModerationRequest(
        chat_id=CHAT_ID,
        message_id=100,
        user_id=USER_ID,
        text=text,
        username="tester",
    )


def flagged_verdict() -> Verdict:
    finding = Finding(
        rule_id="spam.ads",
        title="Реклама",
        category=Category.SPAM,
        severity=Severity.MEDIUM,
        score=40,
        action_hint=ActionHint.CONTRIBUTE,
        detector="test",
    )
    return Verdict(score=40, action=VerdictAction.REVIEW, findings=(finding,))


async def count_texts(db: aiosqlite.Connection) -> int:
    async with db.execute("SELECT COUNT(*) FROM incident_texts") as cur:
        row = await cur.fetchone()
    return int(row[0])


# --------------------------------------------------------------- порт -------


async def test_port_used_for_flagged_and_sqlite_helper_skipped(
    db: aiosqlite.Connection,
) -> None:
    """Явный порт получает текст; старый SQLite-путь не пишет."""
    port = RecordingPort()
    service, repos = build_service(db, port=port)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.event_id is not None
    assert len(port.calls) == 1
    event_id, chat_id, text, now = port.calls[0]
    assert event_id == outcome.event_id
    assert chat_id == CHAT_ID
    assert text == REVIEW_TEXT
    assert now == NOW
    # Порт — единственный писатель: таблица SQLite осталась пустой.
    assert await count_texts(db) == 0


async def test_clean_message_never_reaches_port(db: aiosqlite.Connection) -> None:
    """Условия хранения не расширены: чистое сообщение до порта не доходит."""
    port = RecordingPort()
    service, repos = build_service(db, port=port)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(CLEAN_TEXT))

    assert outcome.verdict is not None
    assert outcome.verdict.action is VerdictAction.ALLOW
    assert port.calls == []


async def test_port_failure_logged_without_text_and_keeps_sanction(
    db: aiosqlite.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """Сбой порта: событие и санкция на месте, ни текст, ни секрет не логируются."""
    secret = "sk_live_DO_NOT_LOG_9f3c2a"
    port = RecordingPort()
    port.fail = True
    # Драйверная ошибка уносит и текст сообщения, и «секрет» в DETAIL.
    port.fail_message = f"pg error: text={REVIEW_TEXT} token={secret}"
    recorder = RecordingExecutor()
    service, repos = build_service(db, port=port, executor=recorder)
    await repos.chats.get_or_create(CHAT_ID)

    with caplog.at_level(logging.ERROR):
        outcome = await service.handle(make_request(REVIEW_TEXT))

    # Модерация не сорвана: событие записано, действия применены.
    assert outcome.event_id is not None
    assert outcome.actions
    assert recorder.actions == list(outcome.actions)
    assert len(port.calls) == 1  # попытка была
    # В лог попали только класс ошибки и ID — без текста и без секрета.
    assert "текст инцидента" in caplog.text
    assert "RuntimeError" in caplog.text
    assert REVIEW_TEXT not in caplog.text
    assert secret not in caplog.text
    # Никакого traceback/сообщения исключения: только одна строка лога.
    failure_records = [r for r in caplog.records if "текст инцидента" in r.getMessage()]
    assert len(failure_records) == 1
    assert failure_records[0].exc_info is None


async def test_port_path_does_not_touch_sqlite_conn() -> None:
    """PG-подобная сборка с портом не ищет SQLite-соединение в ``repos``."""

    class NoConnRepos:
        @property
        def events(self) -> Any:
            raise AssertionError("events.conn не должен читаться при явном порте")

    port = RecordingPort()
    service = object.__new__(ModerationService)
    service.incident_texts = port
    service.clock = lambda: NOW
    service.repos = NoConnRepos()

    await service._store_incident_text(42, CHAT_ID, "текст", flagged_verdict())

    assert len(port.calls) == 1
    assert port.calls[0][:3] == (42, CHAT_ID, "текст")


# ------------------------------------------------------------ регресс ------


async def test_legacy_sqlite_service_without_port_still_persists(
    db: aiosqlite.Connection,
) -> None:
    """Старая сборка без порта пишет текст прежним helper'ом (совместимость)."""
    service, repos = build_service(db, port=None)
    await repos.chats.get_or_create(CHAT_ID)

    outcome = await service.handle(make_request(REVIEW_TEXT))

    assert outcome.event_id is not None
    assert await count_texts(db) == 1
    async with db.execute("SELECT text FROM incident_texts") as cur:
        row = await cur.fetchone()
    assert row[0] == REVIEW_TEXT


def test_recording_port_matches_protocol() -> None:
    """Шпион структурно — фасет (чтобы тест не разошёлся с контрактом)."""
    assert isinstance(RecordingPort(), IncidentTextFacet)
