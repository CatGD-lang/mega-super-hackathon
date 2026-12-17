"""A second verified login never changes the existing portal principal or its orgs."""

import asyncio
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from app.db.database import connect, init_db
from app.services import portal, portal_identity
from web.app import create_app
from web.security import CSRF_COOKIE, CSRF_HEADER

PASSWORD = "Portal-link-test7924!"
OWNER = 42
TARGET = 71


def issue(path, platform, user_id=TARGET, *, now=None):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        code = portal_identity.issue_in_transaction(
            conn, platform, user_id, int(time.time()) if now is None else now,
        )
        assert code
        return code


async def provision(path, platform, user_id=OWNER):
    conn = await connect(path)
    try:
        await init_db(conn)
        # A regular stored account; the separate registration suites exercise each API.
        hashed = await asyncio.to_thread(portal.hash_password, PASSWORD)
        await conn.execute(
            "INSERT INTO portal_accounts(platform,telegram_id,email,password_hash,created_at) "
            "VALUES (?,?,?,?,1)",
            (platform, user_id, f"{platform}{user_id}@example.test", hashed),
        )
        await conn.commit()
        return await portal.create_org(
            conn, user_id, f"Only {platform} {user_id}", platform=platform,
        )
    finally:
        await conn.close()


def client(path):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(path, serve_site=False, secure_cookies=False)),
        base_url="http://testserver",
    )


def headers(web):
    return {"Origin": "http://testserver", CSRF_HEADER: web.cookies[CSRF_COOKIE]}


def login_id(platform, user_id):
    return f"vk:{user_id}" if platform == "vk" else str(user_id)


async def login(web, platform, user_id):
    response = await web.post("/api/auth/login", json={
        "login": login_id(platform, user_id), "password": PASSWORD,
    })
    return response.raise_for_status().json()


def body(platform, code, **changes):
    return {"platform": platform, "user_id": str(TARGET), "password": PASSWORD, "code": code,
            **changes}


@pytest.mark.parametrize("primary,other", [("telegram", "vk"), ("vk", "telegram")])
async def test_link_from_either_platform_keeps_account_org_and_session(tmp_path, primary, other):
    path = tmp_path / "portal.db"
    org = await provision(path, primary)
    another_org = await provision(path, other, OWNER)  # same number is not the same principal
    async with client(path) as web:
        assert (await web.get("/api/auth/me")).status_code == 200
        code = issue(path, other)
        data = body(other, code)
        unauthenticated = await web.post("/api/auth/link-identity", headers=headers(web), json=data)
        assert unauthenticated.status_code == 401
        before = await login(web, primary, OWNER)
        token = web.cookies["portal_sid"]
        response = await web.post("/api/auth/link-identity", headers=headers(web), json=data)
        assert response.status_code == 200, response.text
        assert code not in response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["login_identities"] == {primary: str(OWNER), other: str(TARGET)}
        assert web.cookies["portal_sid"] == token
        replay = await web.post("/api/auth/link-identity", headers=headers(web), json=data)
        assert replay.status_code == 400
        me = await login(web, other, TARGET)
        assert (me["platform"], me["user_id"], me["email"]) == (primary, OWNER, before["email"])
        assert me["active_org_id"] == org["id"]
        assert [row["id"] for row in me["orgs"]] == [org["id"]]
        assert me["permissions"] == before["permissions"]
        assert another_org["id"] != me["active_org_id"]
        registration = await web.post("/api/auth/register", json={
            "platform": other, "telegram_id": TARGET, "email": "new@example.test",
            "password": PASSWORD, "code": code,
        })
        assert registration.status_code == 409


async def test_link_refuses_wrong_scope_password_and_expired_or_replaced_code(tmp_path):
    path = tmp_path / "portal.db"
    await provision(path, "telegram")
    async with client(path) as web:
        await web.get("/api/auth/me")
        await login(web, "telegram", OWNER)
        expired = issue(path, "vk", now=int(time.time()) - portal_identity.TTL)
        assert (await web.post("/api/auth/link-identity", headers=headers(web),
                               json=body("vk", expired))).status_code == 400
        replaced = issue(path, "vk", now=int(time.time()) - 20)
        code = issue(path, "vk")
        for invalid in (body("vk", replaced), body("vk", code, user_id=TARGET + 1),
                        body("vk", code, password="WrongPassword7924!"), body("telegram", code)):
            result = await web.post("/api/auth/link-identity", headers=headers(web), json=invalid)
            assert result.status_code in {400, 409}
            assert code not in result.text
        for invalid_headers in ({}, {"Origin": "http://testserver"},
                                {**headers(web), "Origin": "https://elsewhere.test"}):
            assert (await web.post("/api/auth/link-identity", headers=invalid_headers,
                                   json=body("vk", code))).status_code == 403
        me = (await web.get("/api/auth/me")).json()
        assert me["login_identities"] == {"telegram": str(OWNER)}
        result = await web.post(
            "/api/auth/link-identity", headers=headers(web), json=body("vk", code),
        )
        assert result.status_code == 200


async def test_existing_account_conflict_does_not_consume_code_or_merge(tmp_path):
    path = tmp_path / "portal.db"
    await provision(path, "telegram")
    vk = await provision(path, "vk", TARGET)
    code = issue(path, "vk")
    async with client(path) as web:
        await web.get("/api/auth/me")
        await login(web, "telegram", OWNER)
        result = await web.post(
            "/api/auth/link-identity", headers=headers(web), json=body("vk", code),
        )
        assert result.status_code == 409
        assert (await login(web, "vk", TARGET))["active_org_id"] == vk["id"]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT 1 FROM portal_identity_links").fetchone() is None
        assert conn.execute("SELECT digest FROM portal_identity_codes").fetchone() == (
            portal_identity._digest(code),
        )


async def test_two_accounts_cannot_redeem_same_code(tmp_path):
    path = tmp_path / "portal.db"
    await provision(path, "telegram")
    await provision(path, "telegram", OWNER + 1)
    code = issue(path, "vk")
    async with client(path) as first, client(path) as second:
        for web, user_id in ((first, OWNER), (second, OWNER + 1)):
            await web.get("/api/auth/me")
            await login(web, "telegram", user_id)
        responses = await asyncio.gather(*(web.post(
            "/api/auth/link-identity", headers=headers(web), json=body("vk", code),
        ) for web in (first, second)))
        assert sorted(response.status_code for response in responses) == [200, 400]
