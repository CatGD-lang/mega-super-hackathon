"""Integration of SQLite read models and inline portal authorization."""

import time
from contextlib import asynccontextmanager, closing
from sqlite3 import connect as inspector

import httpx
import pytest

from app.db.database import connect, init_db
from app.services import portal
from web.app import create_app
from web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE

CHAT = -(2**52)
VK_FEED_ACTIONS = {"mute", "ban", "kick", "pin", "delete", "unmute", "unban"}


def test_inline_declares_only_existing_w01_to_w32_routes():
    app = create_app(backend="sqlite", serve_site=False)
    actual = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }
    # W33–W34 deliberately stay out of OpenAPI; W35–W37 are the separate TG app.
    expected = {
        ("GET", "/api/health"),
        ("POST", "/api/auth/register"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/logout"),
        ("GET", "/api/auth/me"),
        ("GET", "/api/auth/avatar"),
        ("POST", "/api/auth/redeem"),
        ("POST", "/api/auth/link-identity"),
        ("GET", "/api/orgs"),
        ("POST", "/api/orgs"),
        ("PATCH", "/api/orgs/{org_id}"),
        ("POST", "/api/orgs/{org_id}/select"),
        ("GET", "/api/orgs/{org_id}/members"),
        ("GET", "/api/orgs/{org_id}/roles"),
        ("POST", "/api/orgs/{org_id}/roles"),
        ("POST", "/api/orgs/{org_id}/invite-codes"),
        ("GET", "/api/orgs/{org_id}/chats"),
        ("GET", "/api/chats"),
        ("GET", "/api/chats/{chat_id}"),
        ("GET", "/api/events"),
        ("GET", "/api/quarantine"),
        ("GET", "/api/dashboard"),
        ("GET", "/api/rules"),
        ("GET", "/api/graph"),
        ("GET", "/api/users"),
        ("GET", "/api/punishments"),
        ("POST", "/api/internal/messages/events"),
        ("GET", "/api/messages/stream"),
        ("GET", "/api/message-feed/chats"),
        ("GET", "/api/message-feed/chats/{chat_id}/messages"),
        ("GET", "/api/message-feed/chats/{chat_id}/messages/{message_id}/media"),
        ("POST", "/api/message-feed/chats/{chat_id}/messages/{message_id}/actions"),
        ("GET", "/api/message-feed/actions/{action_id}"),
    }
    assert actual == expected


@asynccontextmanager
async def initialized(path):
    db = await connect(path)
    try:
        await init_db(db)
        yield db
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_quarantine_original_link_requires_separate_moderate_permission(tmp_path):
    path = tmp_path / "bot.db"
    async with initialized(path) as db:
        org = (await portal.create_org(db, 1))["id"]
        foreign = (await portal.create_org(db, 2))["id"]
        moderator = await portal.create_session(db, 1, active_org_id=org)
        outsider = await portal.create_session(db, 2, active_org_id=foreign)
        await db.execute(
            "INSERT INTO portal_members(org_id,platform,telegram_id,role_key,created_at) "
            "VALUES (?,'vk',1,'admin',0)", (org,),
        )
        viewer = await portal.create_session(db, 1, active_org_id=org, platform="vk")
        now = int(time.time())
        await db.execute(
            "INSERT INTO chats(platform,chat_id,org_id,bot_id,native_peer_id,peer_kind,"
            "enabled,created_at,updated_at) VALUES ('vk',?,?,7,2000000001,'conversation',1,?,?)",
            (CHAT, org, now, now),
        )
        await db.execute(
            "INSERT INTO message_feed_groups(platform,chat_id) VALUES ('vk',?)", (CHAT,),
        )
        await db.execute(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at) "
            "VALUES ('vk',?,31,?,?)", (CHAT, org, now),
        )
        await db.execute(
            "INSERT INTO events(platform,chat_id,org_id,bot_id,message_id,user_id,"
            "verdict,action,created_at) VALUES ('vk',?,?,7,31,4,'review','review',?)",
            (CHAT, org, now),
        )
        await db.commit()

    transport = httpx.ASGITransport(app=create_app(path, serve_site=False))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as web:
        for token, expected in ((moderator, 1), (viewer, 1), (outsider, 0)):
            web.cookies.set("portal_sid", token)
            res = await web.get("/api/quarantine")
            assert res.status_code == 200
            assert res.headers["cache-control"] == "private, no-store"
            assert res.json()["open"] == expected
            if not expected:
                assert res.json()["items"] == []
                continue
            (item,) = res.json()["items"]
            if token == moderator:
                assert item["feed_url"] == (
                    f"/messages.html?org_id={org}&chat_id={CHAT}&message_id=31&created_at={now}"
                )
            else:
                assert "feed_url" not in item
        web.cookies.set("portal_sid", moderator)
        assert (await web.delete("/api/quarantine/1")).status_code == 404
        with closing(inspector(path)) as check:
            check.execute("UPDATE chats SET org_id=? WHERE platform='vk' AND chat_id=?",
                          (foreign, CHAT))
            check.commit()
            assert check.execute("SELECT COUNT(*) FROM feed_actions").fetchone() == (0,)
        for token in (moderator, outsider):
            web.cookies.set("portal_sid", token)
            assert (await web.get("/api/quarantine")).json()["items"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "pin-only", "all-supported"])
async def test_inline_feed_declares_only_explicit_admission_grants(tmp_path, monkeypatch, mode):
    path = tmp_path / "bot.db"
    async with initialized(path) as db:
        org = (await portal.create_org(db, 1, platform="vk"))["id"]
        token = await portal.create_session(db, 1, active_org_id=org, platform="vk")
        now = int(time.time())
        await db.execute(
            "INSERT INTO chats(platform,chat_id,org_id,bot_id,native_peer_id,peer_kind,"
            "enabled,created_at,updated_at) VALUES ('vk',?,?,7,2000000001,'conversation',1,?,?)",
            (CHAT, org, now, now),
        )
        await db.execute("INSERT INTO message_feed_groups(platform,chat_id) VALUES ('vk',?)",
                         (CHAT,))
        await db.execute(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id) "
            "VALUES ('vk',?,31,?,?,4)", (CHAT, org, now),
        )
        releases = {}
        for kind in ("mute", "ban"):
            cur = await db.execute(
                "INSERT INTO punishments (platform,chat_id,org_id,user_id,kind,source,"
                "created_at,effect) VALUES ('vk',?,?,4,?,'manual',?,'emulated')",
                (CHAT, org, kind, now),
            )
            releases["un" + kind] = str(cur.lastrowid)
        await db.commit()

    monkeypatch.setenv("SHIELD_VK_GROUP_ID", "7")
    monkeypatch.setenv("SHIELD_VK_FEED_WEBHOOK_SECRET", "test-publisher-only")
    base = "https://testserver"
    chats = "/api/message-feed/chats"
    action = f"{chats}/{CHAT}/messages/31/actions"
    expected = {"default": set(), "pin-only": {"pin"}, "all-supported": VK_FEED_ACTIONS}[mode]
    grants = {(7, CHAT, org): expected | {"unpin"}, (8, CHAT, org): {"delete"}}
    transport = httpx.ASGITransport(app=create_app(
        path, serve_site=False, secure_cookies=True,
        vk_feed_grants=None if mode == "default" else grants,
    ))
    async with httpx.AsyncClient(transport=transport, base_url=base) as web:
        web.cookies.set(SESSION_COOKIE, token)
        assert (await web.get("/api/auth/me")).status_code == 200
        caps = (await web.get(chats)).json()["items"][0]["capabilities"]
        assert caps == {"actions": sorted(expected)}
        headers = {"origin": base, CSRF_HEADER: web.cookies[CSRF_COOKIE]}
        assert (await web.post(action, json={"action": "pin"})).status_code == 403
        for kind in sorted(VK_FEED_ACTIONS | {"unpin"}):
            body = {"action": kind}
            if kind in releases:
                body["punishment_id"] = releases[kind]
            res = await web.post(action, json=body, headers=headers)
            assert res.status_code == (202 if kind in expected else 403), (kind, res.text)
            if kind in expected:
                ident = res.json()["id"]
                poll = await web.get(f"/api/message-feed/actions/{ident}")
                assert poll.json() == {"status": "queued", "id": ident}
