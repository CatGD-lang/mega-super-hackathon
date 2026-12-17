"""Inline SQLite auth against migrated data, without network or VK credentials."""

import asyncio
import time
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio

from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore
from app.services import portal
from app.vk.domain.portal import PortalStore, VerifiedAdder
from app.vk.transport.events import CHAT_BASE
from web import security
from web.app import create_app

USER = 42
PASSWORD = "Example7924!"
VK_CODE, TG_CODE, NULL_CODE = "00AB0011", "00AB0012", "00AB0013"


@asynccontextmanager
async def db(path):
    conn = await connect(path)
    try:
        yield conn
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def state(tmp_path):
    path = tmp_path / "private-instance.db"
    async with db(path) as conn:
        await init_db(conn)
        await portal.register_account(conn, USER, "tg@example.com", PASSWORD)
        tg = await portal.create_org(conn, USER, "Telegram only")
        vk = await portal.create_org(conn, USER, "VK only", platform="vk")
        now = int(time.time())
        await conn.executemany(
            "INSERT INTO portal_codes(code,org_id,platform,kind,role_key,telegram_id,"
            "created_at,expires_at) VALUES (?,?,?,'connect','owner',?,?,?)",
            [(VK_CODE, vk["id"], "vk", USER, now, now + 600),
             (TG_CODE, tg["id"], "telegram", USER, now, now + 600),
             (NULL_CODE, tg["id"], "telegram", None, now, now + 600)],
        )
        await conn.commit()
    return path, tg["id"], vk["id"]


def client(app, *, ip="192.0.2.1"):
    transport = httpx.ASGITransport(app=app, client=(ip, 9999))
    return httpx.AsyncClient(transport=transport, base_url="https://shield.example")


def form(code=VK_CODE, **kwargs):
    return {"platform": "vk", "user_id": USER, "email": "vk@example.com",
            "password": PASSWORD, "code": code, **kwargs}


@pytest.mark.asyncio
async def test_vk_registration_login_rotation_and_scoped_org_permissions(state):
    path, tg, vk = state
    app = create_app(path, secure_cookies=False, serve_site=False)
    async with client(app) as web:
        for login in (str(USER), "TG@EXAMPLE.COM"):
            result = await web.post("/api/auth/login", json={"login": login, "password": PASSWORD})
            assert (result.json()["platform"], result.json()["active_org_id"]) == ("telegram", tg)
        tg_token = web.cookies.get("portal_sid")
        response = await web.post("/api/auth/register", json=form(f"  {VK_CODE.lower()}  "))
        assert response.status_code == 200 and response.json()["platform"] == "vk"
        assert "httponly" in response.headers["set-cookie"].lower()
        assert web.cookies.get("portal_sid") != tg_token
        me = (await web.get("/api/auth/me")).json()
        assert (me["platform"], me["user_id"], me["telegram_id"], me["active_org_id"]) == (
            "vk", USER, USER, vk,
        )
        assert me["permissions"] and "token" not in me
        assert [row["id"] for row in (await web.get("/api/orgs")).json()["items"]] == [vk]
        assert (await web.post(f"/api/orgs/{tg}/select")).status_code == 403
        assert (await web.patch(f"/api/orgs/{tg}", json={"name": "wrong"})).status_code == 403
        for section in ("chats", "members", "roles"):
            assert (await web.get(f"/api/orgs/{tg}/{section}")).status_code == 403
        assert (await web.get(f"/api/orgs/{vk}/roles")).status_code == 200
        assert (await web.patch(f"/api/orgs/{vk}", json={"name": "ВКонтакте"})).status_code == 200
        assert (await web.post(f"/api/orgs/{vk}/roles", json={
            "key": "watcher", "name": "Watch", "perms": [portal.PERM_CHATS],
        })).status_code == 200
        assert (await web.post(f"/api/orgs/{vk}/invite-codes", json={
            "role_key": "owner",
        })).status_code == 403
        for body in ({"login": f"vk:{USER}"}, {"email": "VK@EXAMPLE.COM"},
                     {"telegram_id": USER, "platform": "vk"}):
            previous = web.cookies.get("portal_sid")
            result = await web.post("/api/auth/login", json={"password": PASSWORD, **body})
            assert result.json()["platform"] == "vk"
            assert previous != web.cookies.get("portal_sid")
            async with db(path) as conn:
                assert await portal.resolve_session(conn, previous, platform=None) is None
        assert (await web.post("/api/auth/login", json={
            "email": "vk@example.com", "platform": "telegram", "password": PASSWORD,
        })).status_code == 401
        token = web.cookies.get("portal_sid")
        assert (await web.post("/api/auth/logout")).status_code == 200
        assert not (await web.get("/api/auth/me")).json()["authenticated"]
        async with db(path) as conn:
            assert await portal.resolve_session(conn, token, platform=None) is None
            assert await portal.resolve_session(conn, tg_token, platform=None) is None


@pytest.mark.asyncio
async def test_vk_code_cannot_reserve_foreign_id_or_be_consumed_twice(state):
    path, tg, vk = state
    app = create_app(path, secure_cookies=False, serve_site=False)
    async with db(path) as conn:
        invite = await portal.create_invite_code(conn, tg, USER, "viewer")
    async with client(app) as first, client(app, ip="192.0.2.2") as second:
        for code in (None, TG_CODE, NULL_CODE, invite["code"]):
            result = await first.post("/api/auth/register", json=form(code))
            assert result.status_code == 400 and not first.cookies.get("portal_sid")
        wrong_actor = await first.post("/api/auth/register", json=form(user_id=USER + 1))
        assert wrong_actor.status_code == 400
        responses = await asyncio.gather(
            first.post("/api/auth/register", json=form()),
            second.post("/api/auth/register", json=form()),
        )
        assert sorted(result.status_code for result in responses) == [200, 409]
        registered = first if responses[0].status_code == 200 else second
        for code in (TG_CODE, VK_CODE):
            refused = await registered.post("/api/auth/redeem", json={"code": code})
            assert refused.status_code == 400
        result = await registered.post("/api/auth/redeem", json={"code": invite["code"]})
        assert (result.json()["active_org_id"], result.json()["role_key"]) == (tg, "viewer")
        assert (await registered.get(f"/api/orgs/{tg}/members")).status_code == 403
        assert (await registered.post(f"/api/orgs/{vk}/select")).json()["role_key"] == "owner"
    async with db(path) as conn:
        rows = await conn.execute_fetchall(
            "SELECT platform, telegram_id, active_org_id FROM portal_sessions",
        )
        assert [tuple(row) for row in rows] == [("vk", USER, vk)]


@pytest.mark.asyncio
async def test_portal_existing_roles_mixed_members_and_verified_retro_link(state):
    path, tg, vk = state
    store = await ScopedStore.open(path, bot_id=8)
    try:
        verified = await store.allocate_chat(CHAT_BASE + 1, "conversation")
        unchecked = await store.allocate_chat(CHAT_BASE + 2, "conversation")
        direct = await store.allocate_chat(USER, "dm")
    finally:
        await store.close()
    await PortalStore(path, bot_id=8).link_chat(verified, VerifiedAdder(verified, USER))
    async with db(path) as conn:
        assert (await conn.execute_fetchall(
            "SELECT added_by,org_id FROM chats WHERE chat_id=?", (verified.chat_id,),
        ))[0][0] == USER
        # A previously confirmed adder without a current chat binding.
        await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?", (verified.chat_id,))
        await conn.commit()
        invite = await portal.create_invite_code(conn, tg, USER, "viewer")
    app = create_app(path, secure_cookies=False, serve_site=False)
    async with client(app) as vk_web, client(app) as tg_web:
        assert (await vk_web.post("/api/auth/register", json=form())).status_code == 200
        assert (await vk_web.post("/api/auth/redeem", json=invite)).status_code == 200
        assert (await tg_web.post("/api/auth/login", json={
            "telegram_id": USER, "password": PASSWORD,
        })).status_code == 200
        members = (await tg_web.get(f"/api/orgs/{tg}/members")).json()["items"]
        assert {(r["platform"], r["telegram_id"], r["role_key"]) for r in members} == {
            ("telegram", USER, "owner"), ("vk", USER, "viewer"),
        }
        new_org = (await vk_web.post("/api/orgs", json={"name": "retro"})).json()
    async with db(path) as conn:
        rows = await conn.execute_fetchall("SELECT chat_id,org_id FROM chats")
        assert dict(map(tuple, rows)) == {
            verified.chat_id: new_org["id"], unchecked.chat_id: None, direct.chat_id: None,
        }


@pytest.mark.asyncio
async def test_vk_existing_account_redeems_addressed_code_and_reads_inactive_org_chats(state):
    path, tg, vk = state
    async with db(path) as conn:
        other = (await portal.create_org(conn, USER, "Second VK org", platform="vk"))["id"]
        now = int(time.time())
        await conn.executemany(
            "INSERT INTO portal_codes(code,org_id,platform,kind,role_key,telegram_id,"
            "created_at,expires_at) VALUES (?,?,'vk','connect','owner',?,?,?)",
            [("00AB0014", other, USER, now, now + 600),
             ("00AB0015", other, USER + 1, now, now + 600)],
        )
        await conn.executemany(
            "INSERT INTO chats(platform,chat_id,title,org_id,bot_id,native_peer_id,peer_kind,"
            "enabled,created_at,updated_at) VALUES ('vk',?,?,?,8,?,?,1,?,?)",
            [(-2**52, "Org chat", vk, CHAT_BASE + 1, "conversation", now, now),
             (-2**52 - 1, "Private", vk, USER, "dm", now, now)],
        )
        await conn.commit()
    app = create_app(path, secure_cookies=False, serve_site=False)
    async with client(app) as web:
        assert (await web.post("/api/auth/register", json=form())).status_code == 200
        assert (await web.post("/api/auth/redeem", json={"code": "00AB0015"})).status_code == 400
        accepted = await web.post("/api/auth/redeem", json={"code": "00AB0014"})
        assert accepted.status_code == 200 and accepted.json()["active_org_id"] == other
        assert (await web.post("/api/auth/redeem", json={"code": "00AB0014"})).status_code == 400
        chats = (await web.get(f"/api/orgs/{vk}/chats")).raise_for_status().json()
        assert [(row["chat_id"], row["platform"]) for row in chats["items"]] == [(-2**52, "vk")]
        assert (await web.get(f"/api/orgs/{tg}/chats")).status_code == 403
        assert (await web.get("/api/chats")).raise_for_status().json()["items"] == []
        assert (await web.get(f"/api/chats/{-2**52}")).status_code == 404
        assert (await web.post(f"/api/orgs/{vk}/select")).status_code == 200
        chat = (await web.get(f"/api/chats/{-2**52}")).raise_for_status().json()
        assert chat["chat_id"] == -2**52 and chat["native_peer_id"] == CHAT_BASE + 1
    async with db(path) as conn:
        row, = await conn.execute_fetchall("SELECT used_at FROM portal_codes WHERE code='00AB0015'")
        assert row["used_at"] is None


@pytest.mark.asyncio
async def test_https_origin_csrf_and_validation_do_not_echo_credentials(state):
    path, _, _ = state
    app = create_app(path, secure_cookies=True, serve_site=False)
    async with client(app) as web:
        url = "/api/auth/register"
        assert (await web.post(url, json=form())).status_code == 403
        assert (await web.post(url, json=form(), headers={
            "Origin": "https://elsewhere.example",
        })).status_code == 403
        first = await web.get("/api/auth/me")
        assert "; secure" in first.headers["set-cookie"].lower()
        headers = {"origin": "https://shield.example", "x-csrf-token": web.cookies["portal_csrf"]}
        invalid = form()
        del invalid["email"]
        rejected = await web.post(url, json=invalid, headers=headers)
        assert rejected.status_code == 422 and PASSWORD not in rejected.text
        assert VK_CODE not in rejected.text
        good = await web.post(url, json=form(), headers=headers)
        assert good.status_code == 200 and "; secure" in good.headers["set-cookie"].lower()
        assert good.headers["cache-control"] == "no-store"
        assert (await web.post("/api/auth/logout", headers={
            "origin": headers["origin"],
        })).status_code == 403
        assert (await web.post("/api/auth/logout", headers=headers)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("bucket", ["code", "principal", "ip"])
async def test_registration_rate_limits_are_independent(state, monkeypatch, bucket):
    path, _, _ = state

    class Clock:
        tick = 60

        def monotonic(self):
            return self.tick

    clock = Clock()
    monkeypatch.setattr(security, "time", clock)

    async def reject(*_args, **_kwargs):
        raise portal.PortalError("code_invalid", "invalid")

    monkeypatch.setattr(portal, "register_vk_account", reject)
    app = create_app(path, secure_cookies=False, serve_site=False)
    for i in range(25 if bucket == "ip" else 7):
        ip = "192.0.2.1" if bucket == "ip" else f"192.0.2.{i+1}"
        data = form("AABBCCDD" if bucket == "code" else f"{i:08X}",
                    user_id=USER if bucket == "principal" else USER + i)
        async with client(app, ip=ip) as web:
            answer = await web.post("/api/auth/register", json=data)
    assert answer.status_code == 429 and answer.headers["retry-after"] == "60"
    clock.tick += 60
    async with client(app, ip=ip) as web:
        assert (await web.post("/api/auth/register", json=data)).status_code == 400


@pytest.mark.asyncio
async def test_vk_avatar_uses_session_platform_and_expires(state):
    path, _, _ = state
    async with client(create_app(path, secure_cookies=False, serve_site=False)) as web:
        assert (await web.post("/api/auth/register", json=form())).status_code == 200
        async with db(path) as conn:
            now = int(time.time())
            await conn.executemany(
                "INSERT INTO portal_avatars(platform,telegram_id,photo,checked_at) "
                "VALUES (?,?,?,?)",
                [("telegram", USER, b"tg", now), ("vk", USER, b"vk", now)],
            )
            await conn.commit()
        assert (await web.get("/api/auth/me")).json()["avatar_url"] == "/api/auth/avatar"
        avatar = await web.get("/api/auth/avatar")
        assert avatar.content == b"vk" and "no-store" in avatar.headers["cache-control"]
        async with db(path) as conn:
            await conn.execute("UPDATE portal_avatars SET checked_at=0 WHERE platform='vk'")
            await conn.commit()
        assert (await web.get("/api/auth/avatar")).status_code == 204


@pytest.mark.asyncio
async def test_login_throttle_shares_email_and_id_bucket_but_not_platform(state, monkeypatch):
    path, _, _ = state
    async with db(path) as conn:
        await portal.register_vk_account(conn, USER, "vk@example.com", PASSWORD, VK_CODE)

    class Clock:
        @staticmethod
        def monotonic():
            return 60

    monkeypatch.setattr(security, "time", Clock())
    checked = []

    async def reject(_conn, user, _password, *, platform):
        checked.append((platform, user))
        raise portal.PortalError("bad_credentials", "invalid")

    monkeypatch.setattr(portal, "authenticate", reject)
    app = create_app(path, secure_cookies=False, serve_site=False)
    async with client(app) as web:
        for i in range(12):
            login = f"vk:{USER}" if i % 2 else "VK@EXAMPLE.COM"
            assert (await web.post("/api/auth/login", json={
                "login": login, "password": PASSWORD,
            })).status_code == 401
        assert (await web.post("/api/auth/login", json={
            "login": f"vk:{USER}", "password": PASSWORD,
        })).status_code == 429
        assert (await web.post("/api/auth/login", json={
            "login": str(USER), "password": PASSWORD,
        })).status_code == 401
    assert checked == [("vk", USER)] * 12 + [("telegram", USER)]


@pytest.mark.asyncio
async def test_readiness_checks_schema_and_health_does_not_expose_path(state, tmp_path):
    path, _, _ = state
    async with client(create_app(path, serve_site=False)) as web:
        assert (await web.get("/api/ready")).status_code == 200
        health = await web.get("/api/health")
        assert health.status_code == 200 and path.name not in health.text
        await web.get("/api/orgs/847208435/chats")
        metrics = await web.get("/metrics")
        assert metrics.status_code == 200 and "847208435" not in metrics.text
        assert 'route="/api/orgs/{org_id}/chats"' in metrics.text
    empty = tmp_path / "empty.db"
    empty.touch()
    async with client(create_app(empty, serve_site=False)) as web:
        assert (await web.get("/api/ready")).status_code == 503


@pytest.mark.asyncio
async def test_metrics_use_separate_operational_token_when_configured(state, monkeypatch):
    path, _, _ = state
    monkeypatch.setenv("SHIELD_WEB_METRICS_TOKEN", "example-ops-token")
    async with client(create_app(path, serve_site=False)) as web:
        for value in (None, "Bearer wrong"):
            res = await web.get("/metrics", headers={"authorization": value} if value else {})
            assert res.status_code == 401 and res.headers["www-authenticate"] == "Bearer"
        assert (await web.get("/api/ready")).status_code == 200
        res = await web.get("/metrics", headers={"authorization": "Bearer example-ops-token"})
        assert res.status_code == 200 and "example-ops-token" not in res.text
