"""T19: истёкшие сессии чистит общий вход сайта, а не VK ``/start``.

Разбор ``ref/VK_PLAN.md`` (T19): эталонная точка входа — ``s/portal.py:create_session``
→ ``purge_expired_sessions``. У VK тот же общий путь, потому что веб-сессию
создаёт только панель, а VK ``/start`` её не создаёт и не является входом в
кабинет. Поэтому здесь фиксируются две вещи:

* VK-меню (``start``/``apply``) не удаляет и не создаёт строки ``portal_sessions``
  и не выполняет сетевых вызовов — чистить там нечего, лишняя мутация не нужна;
* общая чистка при создании сессии удаляет только ``expires_at <= now`` для
  обеих платформ, а действительные TG/VK-сессии остаются, поэтому существующий
  Telegram-сценарий не меняется.
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest_asyncio

from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore
from app.services import portal as web_portal
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.portal import PortalStore
from app.vk.transport.events import IncomingMessage, Quote

NOW = 10_000
BOT = 5
ACTOR = 42


@pytest_asyncio.fixture
async def path(tmp_path):
    db_path = tmp_path / "app.db"
    conn = await connect(db_path)
    try:
        await init_db(conn)
    finally:
        await conn.close()
    return db_path


async def allocate(path, peers, *, bot_id=BOT):
    store = await ScopedStore.open(path, bot_id=bot_id)
    try:
        return [await store.allocate_chat(peer, kind) for peer, kind in peers]
    finally:
        await store.close()


def incoming(chat, *, actor=ACTOR):
    return IncomingMessage(bot_id=chat.bot_id, native_peer_id=chat.native_peer_id,
                           chat_id=chat.chat_id, native_author_id=actor, cmid=1, text="/start")


async def select(event, choices, *, index=1):
    registry = ButtonRegistry(bot_id=event.bot_id)
    menu = registry.prepare(event, choices)
    assert menu.bind(2)
    quote = Quote(-event.bot_id, "", event.native_peer_id, 2)
    reply = replace(event, cmid=3, text=str(index), reply=quote)
    selection = await registry.resolve(reply)
    assert selection is not None
    return reply, selection


def add_session(path, token, platform, telegram_id, *, created_at, expires_at, org_id=None):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO portal_sessions(token, platform, telegram_id, active_org_id, "
            "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (token, platform, telegram_id, org_id, created_at, expires_at),
        )


def sessions(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT token, platform, telegram_id, active_org_id, created_at, expires_at "
            "FROM portal_sessions ORDER BY token"
        ).fetchall()


async def test_vk_start_and_menu_writes_leave_sessions_untouched(path):
    """VK ``/start`` — не вход панели: он не чистит и не создаёт сессии."""
    dm, = await allocate(path, [(ACTOR, "dm")])
    add_session(path, "tg-live", "telegram", 101, created_at=NOW - 10, expires_at=NOW + 60)
    add_session(path, "vk-expired", "vk", ACTOR, created_at=NOW - 10, expires_at=NOW - 1)
    add_session(path, "vk-live", "vk", ACTOR, created_at=NOW - 10, expires_at=NOW + 60,
                org_id=7)
    before = sessions(path)
    assert len(before) == 3

    vk_portal = PortalStore(path, bot_id=BOT, clock=lambda: NOW)
    event = incoming(dm)
    start = await vk_portal.start(event, dm)
    assert start is not None and start.peer_id == ACTOR
    # Истёкшая строка остаётся: /start не «убирает за сайтом» и ничего не мутирует.
    assert sessions(path) == before

    answer, choice = await select(event, start.choices)
    created = await vk_portal.apply(answer, dm, choice)
    assert created is not None and "создана" in created.text
    # Даже запись организации из меню не трогает portal_sessions.
    assert sessions(path) == before
    assert any(row[1] == "vk" and row[2] == ACTOR for row in sessions(path))


async def test_shared_login_purges_only_expired_sessions_of_both_platforms(path):
    """Единственная точка чистки — общий ``create_session`` (T19), не VK API."""
    # ``expires_at == now`` уже истекла по общему сравнению ``<=``.
    add_session(path, "tg-boundary", "telegram", 101, created_at=NOW - 20, expires_at=NOW)
    add_session(path, "tg-live", "telegram", 101, created_at=NOW - 10, expires_at=NOW + 1)
    add_session(path, "vk-expired", "vk", ACTOR, created_at=NOW - 20, expires_at=NOW - 1)
    add_session(path, "vk-live", "vk", ACTOR, created_at=NOW - 10, expires_at=NOW + 60,
                org_id=7)
    assert len(sessions(path)) == 4

    conn = await connect(path)
    try:
        token = await web_portal.create_session(conn, 202, now=NOW)
    finally:
        await conn.close()

    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    # Сырой токен в БД не попадает, как и в эталонном сервисе.
    remaining = sessions(path)
    assert token not in {row[0] for row in remaining}
    assert set(remaining) == {
        ("tg-live", "telegram", 101, None, NOW - 10, NOW + 1),
        (digest, "telegram", 202, None, NOW, NOW + web_portal.SESSION_TTL),
        ("vk-live", "vk", ACTOR, 7, NOW - 10, NOW + 60),
    }


async def test_purge_keeps_live_sessions_and_counts_only_expired(path):
    """Границы общей чистки: будущие TG/VK-сессии не удаляются."""
    add_session(path, "vk-live", "vk", ACTOR, created_at=NOW - 10, expires_at=NOW + 60)
    add_session(path, "tg-live", "telegram", 101, created_at=NOW - 10, expires_at=NOW + 60)
    live = sessions(path)

    conn = await connect(path)
    try:
        assert await web_portal.purge_expired_sessions(conn, now=NOW) == 0
        assert sessions(path) == live
        assert await web_portal.purge_expired_sessions(conn, now=NOW + 61) == 2
    finally:
        await conn.close()
    assert not sessions(path)