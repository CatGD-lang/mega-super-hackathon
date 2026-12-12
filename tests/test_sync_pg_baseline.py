"""Реальный aiogram → PostgreSQL → отдельное ASGI-приложение с собственным пулом."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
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
from app.handlers import moderation  # noqa: E402
from app.middlewares.context import ContextMiddleware  # noqa: E402
from app.middlewares.seen_users import SeenUsersMiddleware  # noqa: E402
from app.services.actions import ActionKind  # noqa: E402
from app.services.moderation import ModerationService  # noqa: E402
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
            await worker.portal.register_account(owner, PASSWORD)
            await worker.portal.create_org(owner, name=f"Организация {owner}")
        await worker.portal.link_chat(CHAT_ID, OWNER)

        recorder = RecordingExecutor()
        texts = PgIncidentTextStore(worker.pool)
        settings = Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=(), database_path=sqlite_path)
        # Собираем только переведённый роутер: остальные PG пока не поддерживают.
        dispatcher = Dispatcher()
        dispatcher.update.outer_middleware(
            ContextMiddleware(
                settings=settings,
                store=worker.store,
                moderation=ModerationService(
                    create_manager(load_ruleset()),
                    worker.store,
                    executor=recorder,
                    incident_texts=texts,
                ),
            )
        )
        dispatcher.message.outer_middleware(SeenUsersMiddleware())
        dispatcher.include_router(moderation.build_router())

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
