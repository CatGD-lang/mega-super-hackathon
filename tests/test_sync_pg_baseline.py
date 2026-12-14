"""Реальный aiogram → PostgreSQL → отдельное ASGI-приложение с собственным пулом."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio

pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
httpx = pytest.importorskip("httpx", reason="ASGITransport требует httpx: web/requirements.txt")

import asyncpg  # noqa: E402
from aiogram import Bot, Dispatcher  # noqa: E402

from app.analysis.manager import create_manager  # noqa: E402
from app.analysis.rules import load_ruleset  # noqa: E402
from app.db.pg.incident_texts import PgIncidentTextStore  # noqa: E402
from app.db.pg.store import open_pg_bundle  # noqa: E402
from app.db.pg.sync_outbox import PgSyncDeleteStore  # noqa: E402
from app.handlers import moderation  # noqa: E402
from app.middlewares.context import ContextMiddleware  # noqa: E402
from app.middlewares.seen_users import SeenUsersMiddleware  # noqa: E402
from app.services.actions import ActionKind  # noqa: E402
from app.services.moderation import ModerationService  # noqa: E402
from app.services.sync_delete_worker import SyncDeleteWorker  # noqa: E402
from app.utils.settings import Settings  # noqa: E402
from tests.pg_support import PG_DSN, available  # noqa: E402
from tests.test_sync_sqlite_baseline import (  # noqa: E402
    CHAT_ID,
    FAKE_TOKEN,
    REVIEW_TEXT,
    RecordingExecutor,
    _make_update,
)
from web.app import create_app  # noqa: E402

pytestmark = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")

OWNER = 101
FOREIGN_OWNER = 202
PASSWORD = "sync-test-password"


@pytest_asyncio.fixture
async def isolated_dsn() -> AsyncIterator[str]:
    schema = f"sync_pg_{uuid4().hex}"
    parts = urlsplit(PG_DSN)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params["search_path"] = schema
    dsn = parts._replace(query=urlencode(params)).geturl()
    conn = await asyncpg.connect(PG_DSN, command_timeout=20)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        try:
            yield dsn
        finally:
            await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await conn.close()


async def _login(client: httpx.AsyncClient, telegram_id: int) -> None:
    result = await client.post(
        "/api/auth/login", json={"telegram_id": telegram_id, "password": PASSWORD}
    )
    result.raise_for_status()


def _moderation_dispatcher(settings, store, texts, recorder) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(
        ContextMiddleware(
            settings=settings,
            store=store,
            moderation=ModerationService(
                create_manager(load_ruleset()), store, executor=recorder, incident_texts=texts
            ),
        )
    )
    dispatcher.message.outer_middleware(SeenUsersMiddleware())
    dispatcher.include_router(moderation.build_router())
    return dispatcher


async def test_pg_bot_event_is_visible_only_to_its_org(
    isolated_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Событие не подставляется в БД; штатный polling/webhook не запускается."""
    monkeypatch.setenv("SHIELD_PG_POOL", "2")
    monkeypatch.setenv("SHIELD_CSRF", "0")
    sqlite_path = tmp_path / "must-not-exist.db"
    worker = await open_pg_bundle(isolated_dsn, pool_size=2)
    try:
        await worker.store.chats.get_or_create(CHAT_ID, title="Тестовый чат")
        for owner in (OWNER, FOREIGN_OWNER):
            await worker.portal.register_account(owner, f"owner{owner}@example.com", PASSWORD)
            await worker.portal.create_org(owner, name=f"Организация {owner}")
        await worker.portal.link_chat(CHAT_ID, OWNER)

        recorder = RecordingExecutor()
        texts = PgIncidentTextStore(worker.pool)
        settings = Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=(), database_path=sqlite_path)
        # Собираем только переведённый роутер: остальные PG пока не поддерживают.
        dispatcher = _moderation_dispatcher(settings, worker.store, texts, recorder)

        app = create_app(sqlite_path, backend="pg", pg_dsn=isolated_dsn, secure_cookies=False)
        async with app.router.lifespan_context(app):
            assert app.state.bundle is not None
            assert app.state.bundle.pool is not worker.pool
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                await _login(client, OWNER)
                assert (await client.get("/api/events")).raise_for_status().json()["items"] == []

                bot = Bot(token=FAKE_TOKEN)
                try:
                    await dispatcher.feed_update(bot, _make_update(REVIEW_TEXT))
                finally:
                    await bot.session.close()

                assert [action.kind for action in recorder.actions] == [ActionKind.NOTIFY_ADMINS]
                (stored,) = await worker.store.events.recent(chat_id=CHAT_ID)
                assert await texts.get(stored.id) == REVIEW_TEXT
                org_id = await worker.pool.fetchval(
                    "SELECT org_id FROM chats WHERE chat_id = $1", CHAT_ID
                )
                target = await worker.store.events.delete_target(
                    created_at=stored.created_at, event_id=stored.id, org_id=org_id
                )
                assert target is not None
                assert target.bot_id == bot.id
                assert target.chat_id == CHAT_ID
                assert target.message_id == stored.message_id

                journal = (await client.get("/api/events")).raise_for_status().json()
                assert journal["total"] == 1
                (item,) = journal["items"]
                assert item["id"] == stored.id
                assert item["chat_id"] == CHAT_ID
                assert item["verdict"] == "review"
                assert item["rule_id"] == stored.rule_id
                assert stored.rule_id

                dashboard = (await client.get("/api/dashboard")).raise_for_status().json()
                assert dashboard["scoped"] is True
                assert dashboard["kpis"]["events_total"] == 1
                assert dashboard["verdicts"]["review"] == 1

                client.cookies.clear()
                await _login(client, FOREIGN_OWNER)
                foreign = (await client.get("/api/events")).raise_for_status().json()
                assert foreign["total"] == 0
                assert foreign["items"] == []
                foreign_dashboard = (await client.get("/api/dashboard")).raise_for_status().json()
                assert foreign_dashboard["scoped"] is True
                assert foreign_dashboard["kpis"]["events_total"] == 0
    finally:
        await worker.close()

    assert not sqlite_path.exists()


@pytest.mark.parametrize("confirmed", [True, False])
async def test_site_delete_routes_to_origin_and_reports_confirmed_outcome(
    isolated_dsn: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    monkeypatch.setenv("SHIELD_PG_POOL", "2")
    monkeypatch.setenv("SHIELD_CSRF", "0")
    sqlite_path = tmp_path / "must-not-exist.db"
    bot = Bot(token=FAKE_TOKEN)
    origin = SimpleNamespace(id=bot.id, delete_message=AsyncMock(return_value=confirmed))
    other = SimpleNamespace(id=bot.id + 1, delete_message=AsyncMock())
    worker = await open_pg_bundle(isolated_dsn, pool_size=2)
    try:
        await worker.store.chats.get_or_create(CHAT_ID, title="Тестовый чат")
        for owner in (OWNER, FOREIGN_OWNER):
            await worker.portal.register_account(owner, f"owner{owner}@example.com", PASSWORD)
            await worker.portal.create_org(owner, name=f"Организация {owner}")
        await worker.portal.link_chat(CHAT_ID, OWNER)
        settings = Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=(), database_path=sqlite_path)
        dispatcher = _moderation_dispatcher(
            settings, worker.store, PgIncidentTextStore(worker.pool), RecordingExecutor()
        )
        await dispatcher.feed_update(bot, _make_update(REVIEW_TEXT, message_id=73))
        (event,) = await worker.store.events.recent(chat_id=CHAT_ID)
        org_id = await worker.pool.fetchval("SELECT org_id FROM chats WHERE chat_id = $1", CHAT_ID)
        foreign_org = await worker.pool.fetchval(
            "SELECT id FROM portal_orgs WHERE owner_telegram_id = $1", FOREIGN_OWNER
        )
        app = create_app(
            sqlite_path,
            backend="pg",
            pg_dsn=isolated_dsn,
            secure_cookies=False,
            sync_actions_queue=PgSyncDeleteStore(worker.pool),
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                await _login(client, OWNER)
                profile = (await client.get("/api/auth/me")).raise_for_status()
                assert profile.headers["Cache-Control"] == "no-store"
                assert profile.json()["capabilities"]["delete_message"] is True
                prefix = f"/api/orgs/{org_id}/actions"
                key = {"event_id": event.id, "event_created_at": event.created_at}
                headers = {"X-CSRF-Token": client.cookies["portal_csrf"]}
                blocked = await client.post(f"{prefix}/delete-message", json=key)
                assert blocked.status_code == 403
                legacy_id = await worker.store.events.add(
                    CHAT_ID, message_id=72, verdict="review", now=event.created_at
                )
                legacy = await client.post(
                    f"{prefix}/delete-message", json={**key, "event_id": legacy_id}, headers=headers
                )
                assert legacy.status_code == 409
                assert legacy.json()["detail"] == {"code": "bot_unresolved"}
                protected_id = await worker.store.events.add(
                    CHAT_ID,
                    message_id=74,
                    verdict="review",
                    bot_id=bot.id,
                    action="notify_admins+send_help",
                    now=event.created_at,
                )
                assert (
                    await client.post(
                        f"{prefix}/delete-message",
                        json={**key, "event_id": protected_id},
                        headers=headers,
                    )
                ).status_code == 404
                queued = await client.post(f"{prefix}/delete-message", json=key, headers=headers)
                assert queued.status_code == 202, queued.text
                action_id = queued.json()["action_id"]
                status_url = f"{prefix}/{action_id}"
                pending = (await client.get(status_url)).raise_for_status()
                assert pending.headers["Cache-Control"] == "no-store"
                assert pending.json()["status"] == "queued"
                assert not await SyncDeleteWorker(other, PgSyncDeleteStore(worker.pool)).run_once()
                other.delete_message.assert_not_awaited()
                restarted = await open_pg_bundle(isolated_dsn, pool_size=2)
                try:
                    assert await SyncDeleteWorker(
                        origin, PgSyncDeleteStore(restarted.pool)
                    ).run_once()
                finally:
                    await restarted.close()
                origin.delete_message.assert_awaited_once_with(chat_id=CHAT_ID, message_id=73)
                status = (await client.get(status_url)).raise_for_status().json()
                if confirmed:
                    assert (status["status"], status["outcome"]) == ("succeeded", "deleted")
                else:
                    assert status["status"] == "failed"
                    assert status["error"] == {"code": "unconfirmed", "retryable": False}
                    assert "outcome" not in status
                duplicate = await client.post(f"{prefix}/delete-message", json=key, headers=headers)
                assert duplicate.status_code == 200 and duplicate.json()["action_id"] == action_id
                assert not await SyncDeleteWorker(origin, PgSyncDeleteStore(worker.pool)).run_once()

                client.cookies.clear()
                await _login(client, FOREIGN_OWNER)
                await client.get("/api/auth/me")
                headers = {"X-CSRF-Token": client.cookies["portal_csrf"]}
                foreign_prefix = f"/api/orgs/{foreign_org}/actions"
                hidden = await client.get(f"{foreign_prefix}/{action_id}")
                assert hidden.status_code == 404
                assert hidden.headers["Cache-Control"] == "no-store"
                foreign = await client.post(
                    f"{foreign_prefix}/delete-message", json=key, headers=headers
                )
                assert foreign.status_code == 404
    finally:
        await worker.close()
        await bot.session.close()
    assert not sqlite_path.exists()
