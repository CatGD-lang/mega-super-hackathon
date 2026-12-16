import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
import pytest_asyncio

from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore
from app.vk.domain.buttons import ButtonRegistry, Choice
from app.vk.domain.portal import PortalStore, VerifiedAdder
from app.vk.transport.events import CHAT_BASE, IncomingMessage, MemberChange, Quote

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


def add_org(path, *, platform="vk", owner=ACTOR, name="Test", time=NOW):
    with closing(sqlite3.connect(path)) as conn, conn:
        return conn.execute(
            "INSERT INTO portal_orgs(owner_platform, owner_telegram_id, name, created_at) "
            "VALUES (?, ?, ?, ?)", (platform, owner, name, time),
        ).lastrowid


def rows(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


@pytest.mark.asyncio
async def test_dm_owner_creation_and_retro_link_only_verified_scoped_conversation(path):
    dm, verified, unverified, other_actor = await allocate(path, [
        (ACTOR, "dm"), (CHAT_BASE + 1, "conversation"), (CHAT_BASE + 2, "conversation"),
        (CHAT_BASE + 3, "conversation"),
    ])
    other_bot, = await allocate(path, [(CHAT_BASE + 1, "conversation")], bot_id=6)
    telegram_org = add_org(path, platform="telegram")
    portal = PortalStore(path, bot_id=BOT, clock=lambda: NOW)
    assert await portal.link_chat(verified, VerifiedAdder(verified, ACTOR)) is None
    member_hint = MemberChange(
        bot_id=BOT, native_peer_id=unverified.native_peer_id, native_author_id=ACTOR,
        action="chat_invite_user", member_id=-BOT,
    )
    assert await portal.link_chat(unverified, member_hint) is None
    assert await portal.link_chat(unverified, VerifiedAdder(verified, ACTOR)) is None
    assert await portal.link_chat(dm, VerifiedAdder(dm, ACTOR)) is None
    assert await portal.link_chat(other_bot, VerifiedAdder(other_bot, ACTOR)) is None
    assert await portal.link_chat(other_actor, VerifiedAdder(other_actor, 43)) is None
    await PortalStore(path, bot_id=6).link_chat(other_bot, VerifiedAdder(other_bot, ACTOR))
    start = await portal.start(incoming(dm), dm)
    assert start.peer_id == ACTOR and f"VK ID: {ACTOR}" in start.text
    assert await portal.start(incoming(dm, actor=43), dm) is None
    assert await portal.start(replace(incoming(dm), bot_id=6), dm) is None
    assert await portal.start(incoming(dm), replace(dm, chat_id=dm.chat_id - 99)) is None
    greeting = await portal.start(incoming(verified), verified)
    assert greeting.peer_id == verified.native_peer_id and not greeting.choices
    assert "VK ID" not in greeting.text
    answer, choice = await select(incoming(dm), start.choices)
    assert await portal.apply(answer, verified, choice) is None
    assert "создана" in (await portal.apply(answer, dm, choice)).text
    assert await portal.apply(answer, dm, choice) is None
    [(vk_org,)] = rows(path, "SELECT id FROM portal_orgs WHERE owner_platform = 'vk'")
    assert vk_org != telegram_org
    assert rows(path, "SELECT org_id, platform, telegram_id, role_key FROM portal_members") == [
        (vk_org, "vk", ACTOR, "owner"),
    ]
    assert dict(rows(path, "SELECT chat_id, org_id FROM chats")) == {
        verified.chat_id: vk_org, dm.chat_id: None, unverified.chat_id: None,
        other_bot.chat_id: None, other_actor.chat_id: None,
    }
    assert await portal.link_chat(verified, VerifiedAdder(verified, 43)) is None
    assert await portal.link_chat(verified, VerifiedAdder(verified, ACTOR)) == vk_org
    newest = add_org(path)
    assert await portal.link_chat(unverified, VerifiedAdder(unverified, ACTOR)) == newest
    assert await portal.link_chat(verified, VerifiedAdder(verified, ACTOR)) == vk_org


@pytest.mark.asyncio
async def test_addressed_code_expiry_collision_and_repr(path, monkeypatch, caplog):
    dm, = await allocate(path, [(ACTOR, "dm")])
    portal = PortalStore(path, bot_id=BOT, clock=lambda: NOW)
    event = incoming(dm)
    start = await portal.start(event, dm)
    tg = add_org(path, platform="telegram")
    other = add_org(path, owner=43)
    answer, choice = await select(event, start.choices, index=2)
    assert "Сначала" in (await portal.apply(answer, dm, choice)).text

    for foreign_org in (tg, other):
        # Even if the server issued an erroneous choice, the portal rechecks actual ownership.
        answer, choice = await select(event, (Choice("Чужая", "code_org", foreign_org),))
        assert "недоступна" in (await portal.apply(answer, dm, choice)).text
    assert not rows(path, "SELECT code FROM portal_codes")

    org = add_org(path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "INSERT INTO portal_codes(code, org_id, kind, role_key, telegram_id, created_at, "
            "expires_at) VALUES ('11111111', ?, 'connect', 'owner', ?, 1, 2)", (tg, ACTOR),
        )
    candidates = iter(("11111111", "abcdef12"))
    monkeypatch.setattr("app.vk.domain.portal.secrets.token_hex", lambda _: next(candidates))
    answer, choice = await select(event, start.choices, index=2)
    with caplog.at_level("DEBUG"):
        reply = await portal.apply(answer, dm, choice)
    assert reply.peer_id == ACTOR and not reply.choices and reply.sensitive
    assert "ABCDEF12" in reply.text and "5 мин" in reply.text
    assert "ABCDEF12" not in repr(reply) and "ABCDEF12" not in caplog.text
    assert rows(path, """
        SELECT code, org_id, platform, kind, role_key, telegram_id, created_at, expires_at, used_at
        FROM portal_codes WHERE platform = 'vk'
    """) == [("ABCDEF12", org, "vk", "connect", "owner", ACTOR, NOW, NOW + 300, None)]


@pytest.mark.asyncio
async def test_picker_rechecks_owner_after_stale_menu(path):
    dm, = await allocate(path, [(ACTOR, "dm")])
    portal = PortalStore(path, bot_id=BOT)
    event = incoming(dm)
    first = add_org(path, name="x" * 120 + "\n")
    second = add_org(path)
    start = await portal.start(event, dm)
    answer, choice = await select(event, start.choices, index=2)
    picker = await portal.apply(answer, dm, choice)
    assert [option.org_id for option in picker.choices] == [first, second]
    assert all(len(option.label) <= 40 and option.label.isprintable() for option in picker.choices)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE portal_orgs SET owner_telegram_id = 43 WHERE id = ?", (first,))
    answer, choice = await select(event, picker.choices)
    assert "недоступна" in (await portal.apply(answer, dm, choice)).text
    assert not rows(path, "SELECT code FROM portal_codes")


@pytest.mark.asyncio
async def test_org_quota_atomic_for_vk_owner_across_communities(path):
    dm, = await allocate(path, [(ACTOR, "dm")])
    other_dm, = await allocate(path, [(ACTOR, "dm")], bot_id=6)
    portals = [PortalStore(path, bot_id=BOT), PortalStore(path, bot_id=6)]
    for _ in range(9):
        add_org(path)
    add_org(path, platform="telegram")
    sends = []
    for portal, chat in zip(portals, (dm, other_dm), strict=True):
        event = incoming(chat)
        menu = await portal.start(event, chat)
        answer, choice = await select(event, menu.choices)
        sends.append(portal.apply(answer, chat, choice))
    replies = await asyncio.gather(*sends)
    assert sum("Лимит: 10" in reply.text for reply in replies) == 1
    assert sum("создана" in reply.text for reply in replies) == 1
    assert rows(path, "SELECT COUNT(*) FROM portal_orgs WHERE owner_platform = 'vk'") == [(10,)]
