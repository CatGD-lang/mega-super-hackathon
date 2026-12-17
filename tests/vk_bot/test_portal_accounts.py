"""Scoped portal principal contract against migrated SQLite (no network)."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.db.database import connect
from app.services import portal
from app.vk.domain.portal import PortalStore, VerifiedAdder
from app.vk.transport.events import CHAT_BASE

from .test_portal_cleanup import ACTOR, BOT, NOW, allocate, incoming, select
from .test_portal_cleanup import path as db_path

__all__ = ["db_path"]

PASSWORD = "Example7924!"


async def rows(conn, statement, args=()):
    async with conn.execute(statement, args) as cur:
        return [tuple(row) for row in await cur.fetchall()]


async def test_real_vk_menu_code_registers_only_vk_principal(db_path):
    dm, = await allocate(db_path, [(ACTOR, "dm")])
    store = PortalStore(db_path, bot_id=BOT, clock=lambda: NOW)
    event = incoming(dm)
    start = await store.start(event, dm)
    reply, choice = await select(event, start.choices)
    assert await store.apply(reply, dm, choice) is not None
    reply, choice = await select(event, start.choices, index=2)
    issued = await store.apply(reply, dm, choice)
    assert issued.peer_id == ACTOR

    async with db(db_path) as conn:
        (org, code), = await rows(conn, "SELECT org_id,code FROM portal_codes WHERE platform='vk'")
        assert code in issued.text
        await portal.register_account(conn, ACTOR, "test@tg.example", PASSWORD)
        tg_token = await portal.create_session(conn, ACTOR, now=NOW)
        vk_token = await portal.register_vk_account(
            conn, ACTOR, "test@vk.example", PASSWORD, code.lower(), now=NOW,
        )
        assert await portal.resolve_session(conn, vk_token, now=NOW) is None
        assert await portal.resolve_session(conn, vk_token, platform=None, now=NOW) == {
            "token": vk_token, "telegram_id": ACTOR, "active_org_id": org, "platform": "vk",
        }
        assert not await rows(conn, "SELECT 1 FROM portal_sessions WHERE token=?", (vk_token,))
        assert await portal.authenticate(conn, ACTOR, PASSWORD, platform="vk") == ACTOR
        assert await portal.authenticate(conn, "test@vk.example", PASSWORD, platform="vk") == ACTOR
        with pytest.raises(portal.PortalError, match="неверный"):
            await portal.authenticate(conn, "test@vk.example", PASSWORD)
        assert await portal.get_account_email(conn, ACTOR) == "test@tg.example"
        assert await portal.get_account_email(conn, ACTOR, platform="vk") == "test@vk.example"
        assert await portal.list_orgs(conn, ACTOR) == []
        assert (await portal.list_orgs(conn, ACTOR, platform="vk"))[0]["id"] == org

        # Same-number, even formal owner: no VK ownership via a Telegram login.
        await conn.execute(
            "INSERT INTO portal_members VALUES (?,?,'owner',?,'telegram')", (org, ACTOR, NOW),
        )
        await conn.commit()
        assert portal.PERM_MODERATE not in await portal.member_permissions(conn, org, ACTOR)
        assert portal.PERM_MODERATE in await portal.member_permissions(
            conn, org, ACTOR, platform="vk",
        )
        assert {m["platform"] for m in await portal.members(conn, org, include_platform=True)} == {
            "telegram", "vk",
        }
        await portal.destroy_session(conn, vk_token)  # Legacy TG code cannot delete a VK session.
        assert await portal.resolve_session(conn, vk_token, platform="vk", now=NOW)
        await portal.destroy_session(conn, vk_token, platform=None)
        assert await portal.resolve_session(conn, vk_token, platform="vk", now=NOW) is None
        assert await portal.resolve_session(conn, tg_token, now=NOW)


@asynccontextmanager
async def db(path):
    conn = await connect(path)
    try:
        yield conn
    finally:
        await conn.close()


async def seed(conn, *, platform="vk", address=ACTOR, kind="connect", role="owner",
               expires=NOW + 60, used=None, owner=ACTOR):
    await conn.execute("INSERT INTO portal_orgs VALUES (1,?,'Org',?,?)", (owner, NOW, platform))
    await conn.execute(
        "INSERT INTO portal_codes(code,org_id,platform,kind,role_key,telegram_id,created_at,"
        "expires_at,used_at) VALUES ('A012B345',1,?,?,?,?,?,?,?)",
        (platform, kind, role, address, NOW, expires, used),
    )
    await conn.commit()


async def test_web_org_service_only_retro_links_verified_conversations(db_path):
    verified, unchecked, dm = await allocate(db_path, [
        (CHAT_BASE + 1, "conversation"), (CHAT_BASE + 2, "conversation"), (ACTOR, "dm"),
    ])
    second, = await allocate(db_path, [(CHAT_BASE + 1, "conversation")], bot_id=BOT + 1)
    for chat in (verified, second):
        store = PortalStore(db_path, bot_id=chat.bot_id)
        assert await store.link_chat(chat, VerifiedAdder(chat, ACTOR)) is None
    async with db(db_path) as conn:
        await conn.execute(
            "INSERT INTO chats(chat_id,added_by,created_at,updated_at) VALUES (-15,?,?,?)",
            (ACTOR, NOW, NOW),
        )
        await conn.execute("UPDATE chats SET added_by=? WHERE chat_id=?", (ACTOR, dm.chat_id))
        await conn.commit()
        org = await portal.create_org(conn, ACTOR, platform="vk")
        assert dict(await rows(conn, "SELECT chat_id,org_id FROM chats")) == {
            verified.chat_id: org["id"], second.chat_id: org["id"],
            unchecked.chat_id: None, dm.chat_id: None, -15: None,
        }


@pytest.mark.parametrize(("override", "error"), [
    ({"platform": "telegram"}, "code_invalid"), ({"address": None}, "code_invalid"),
    ({"address": ACTOR + 1}, "code_invalid"), ({"owner": ACTOR + 1}, "code_invalid"),
    ({"kind": "invite", "role": "viewer"}, "code_invalid"),
    ({"kind": "invite"}, "code_invalid"), ({"role": "admin"}, "code_invalid"),
    ({"expires": NOW}, "code_expired"), ({"used": NOW}, "code_used"),
])
async def test_unproven_vk_registration_leaves_no_rows(db_path, override, error):
    async with db(db_path) as conn:
        await seed(conn, **override)
        with pytest.raises(portal.PortalError) as exc:
            await portal.register_vk_account(
                conn, ACTOR, "test@vk.example", PASSWORD, "A012B345", now=NOW,
            )
        assert exc.value.code == error
        for table in ("portal_accounts", "portal_members", "portal_sessions"):
            assert not await rows(conn, f"SELECT 1 FROM {table}")
        assert await rows(conn, "SELECT used_at FROM portal_codes") == [(override.get("used"),)]


async def test_vk_registration_race_and_email_conflict_are_atomic(db_path):
    async with db(db_path) as conn:
        await seed(conn)
        await portal.register_account(conn, ACTOR, "taken@tg.example", PASSWORD)
        with pytest.raises(portal.PortalError) as exc:
            await portal.register_vk_account(
                conn, ACTOR, "TAKEN@TG.EXAMPLE", PASSWORD, "A012B345", now=NOW,
            )
        assert exc.value.code == "email_exists"
        assert await rows(conn, "SELECT used_at FROM portal_codes") == [(None,)]
        assert not await rows(conn, "SELECT 1 FROM portal_members")

    async def register(email):
        async with db(db_path) as conn:
            return await portal.register_vk_account(
                conn, ACTOR, email, PASSWORD, "A012B345", now=NOW,
            )

    outcomes = await asyncio.gather(
        register("first@vk.example"), register("second@vk.example"), return_exceptions=True,
    )
    token, = [value for value in outcomes if isinstance(value, str)]
    error, = [value for value in outcomes if isinstance(value, portal.PortalError)]
    assert error.code == "account_exists"
    async with db(db_path) as conn:
        assert await rows(conn, "SELECT used_at FROM portal_codes") == [(NOW,)]
        assert await rows(conn, "SELECT platform FROM portal_sessions") == [("vk",)]
        assert await rows(conn, "SELECT platform,role_key FROM portal_members") == [("vk", "owner")]
        assert await portal.resolve_session(conn, token, platform="vk", now=NOW)


async def test_invite_needs_existing_vk_account_and_is_not_identity_link(db_path):
    async with db(db_path) as conn:
        await seed(conn, platform="telegram", address=None, kind="invite", role="viewer")
        await portal.register_account(conn, ACTOR, "test@tg.example", PASSWORD)
        with pytest.raises(portal.PortalError, match="нет VK-аккаунта"):
            await portal.redeem_code(conn, "A012B345", ACTOR, platform="vk", now=NOW)
        assert await rows(conn, "SELECT used_at FROM portal_codes") == [(None,)]
        await conn.execute("INSERT INTO portal_accounts VALUES (?, 'fixture', ?, ?, 'vk')",
                           (ACTOR, NOW, "test@vk.example"))
        await conn.commit()
        token = await portal.create_session(conn, ACTOR, platform="vk", now=NOW)
        with pytest.raises(portal.PortalError, match="нет доступа"):
            await portal.select_org(conn, token, 1, ACTOR, platform="vk", now=NOW)
        result = await portal.redeem_code(conn, "A012B345", ACTOR, platform="vk", now=NOW)
        assert result["role_key"] == "viewer"
        await portal.select_org(conn, token, 1, ACTOR, platform="vk", now=NOW)
        session = await portal.resolve_session(conn, token, platform="vk", now=NOW)
        assert session["active_org_id"] == 1
        assert portal.PERM_MODERATE not in await portal.member_permissions(
            conn, 1, ACTOR, platform="vk",
        )
        assert await portal.get_membership(conn, 1, ACTOR) is None
        with pytest.raises(portal.PortalError, match="уже использован"):
            await portal.redeem_code(conn, "A012B345", ACTOR, now=NOW)
