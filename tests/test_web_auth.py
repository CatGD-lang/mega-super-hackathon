"""HTTP-портал Phylax Chat Manager: регистрация, вход, организации, коды, скоупинг.

Тесты идут через ``TestClient`` по временной БД (как ``test_web_api.py``):
сеть не нужна, cookie проходит через клиент. Домен проверяется отдельно в
``test_portal_service.py``.
"""

from __future__ import annotations

import sqlite3
import time

import pytest

pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
pytest.importorskip("httpx", reason="TestClient требует httpx: web/requirements.txt")

from fastapi.testclient import TestClient  # noqa: E402

from app.db.repositories import Repositories  # noqa: E402
from app.services import portal  # noqa: E402
from app.services.profile_avatar import MAX_AGE_SECONDS  # noqa: E402
from web.app import SESSION_COOKIE, create_app  # noqa: E402

OWNER = 101
INVITEE = 202
VIEWER = 303
STRANGER = 909
PASSWORD = "secret123"
ORG_CHAT = -100111
FOREIGN_CHAT = -100222


@pytest.fixture
async def seeded(db):
    """Организация владельца, привязанный и чужой чат, аккаунты и коды."""
    repos = Repositories.from_connection(db)
    base = int(time.time())
    await repos.chats.get_or_create(ORG_CHAT, title="Орг-чат", now=base - 1000)
    await repos.chats.get_or_create(FOREIGN_CHAT, title="Чужой чат", now=base - 1000)
    await repos.events.add(
        ORG_CHAT,
        verdict="block",
        score=80,
        findings=[{"rule_id": "recruit_phone", "category": "RECRUITMENT"}],
        rule_id="recruit_phone",
        action="delete,ban",
        now=base - 900,
    )
    await repos.events.add(
        FOREIGN_CHAT, verdict="review", score=40, rule_id="spam_ad", now=base - 800
    )

    await portal.register_account(db, OWNER, "owner@example.com", PASSWORD)
    org = await portal.create_org(db, OWNER, "Щит · Университет")
    await portal.link_chat(db, ORG_CHAT, OWNER)

    await portal.register_account(db, INVITEE, "invitee@example.com", PASSWORD)
    other = await portal.create_org(db, STRANGER, "Чужая")

    connect = await portal.create_connect_code(db, org["id"], OWNER)
    invite = await portal.create_invite_code(db, org["id"], OWNER, "viewer")
    expired = await portal.create_connect_code(
        db, org["id"], OWNER, now=base - portal.CONNECT_CODE_TTL - 10
    )

    cur = await db.execute("PRAGMA database_list")
    row = (await cur.fetchall())[0]
    return {
        "path": row["file"],
        "owner": int(OWNER),
        "org_id": org["id"],
        "other_org_id": other["id"],
        "connect": connect["code"],
        "invite": invite["code"],
        "expired": expired["code"],
    }


@pytest.fixture
def client(seeded) -> TestClient:
    return TestClient(create_app(seeded["path"]))


def login(client: TestClient, telegram_id: int | str, password: str = PASSWORD):
    return client.post("/api/auth/login", json={"login": str(telegram_id), "password": password})


def register(
    client: TestClient,
    telegram_id: int,
    password: str = PASSWORD,
    email: str | None = None,
):
    return client.post(
        "/api/auth/register",
        json={
            "telegram_id": telegram_id,
            "email": f"user{telegram_id}@example.com" if email is None else email,
            "password": password,
        },
    )


# --- Гость и регистрация -------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "dashboard",
        "chats",
        f"chats/{ORG_CHAT}",
        "events",
        "quarantine",
        "rules",
        "graph",
        "users",
        "punishments",
    ],
)
def test_dashboard_data_requires_login(client, path: str) -> None:
    assert client.get(f"/api/{path}").status_code == 401


def test_register_sets_cookie_and_starts_empty(client, seeded) -> None:
    # Новый аккаунт без кода подключения: организация не подставлена.
    response = register(client, INVITEE + 100)
    assert response.status_code == 200
    assert SESSION_COOKIE in client.cookies

    me = client.get("/api/auth/me").json()
    assert me["authenticated"] is True
    assert me["telegram_id"] == INVITEE + 100
    assert me["email"] == f"user{INVITEE + 100}@example.com"
    assert me["orgs"] == []
    assert me["permissions"] == []

    dashboard = client.get("/api/dashboard").json()
    assert dashboard["scoped"] is True
    assert dashboard["kpis"]["chats_total"] == 0
    assert dashboard["kpis"]["chats_linked"] == 0
    assert dashboard["kpis"]["events_total"] == 0
    assert client.get("/api/chats").json()["total"] == 0

    # Владелец с организацией видит только свои чаты.
    assert login(client, seeded["owner"]).status_code == 200
    dash = client.get("/api/dashboard").json()
    assert dash["scoped"] is True
    assert dash["kpis"]["chats_total"] == 1


def test_register_rejects_weak_and_duplicate(client) -> None:
    assert register(client, INVITEE + 101, "short1").status_code == 400
    assert register(client, OWNER).status_code == 409
    # Занятый email — тоже 409; кривой email — 400.
    assert register(client, INVITEE + 102, email="owner@example.com").status_code == 409
    assert register(client, INVITEE + 103, email="not-an-email").status_code == 400
    assert register(client, INVITEE + 104, email="").status_code == 400


def test_login_by_email_and_legacy_payload(client, seeded) -> None:
    # Новый клиент: одно поле login — email или Telegram ID.
    by_email = client.post(
        "/api/auth/login", json={"login": " OWNER@example.com ", "password": PASSWORD}
    )
    assert by_email.status_code == 200
    assert by_email.json()["email"] == "owner@example.com"
    assert client.post(
        "/api/auth/login", json={"login": str(OWNER), "password": PASSWORD}
    ).status_code == 200

    # Старые клиенты: {telegram_id, password} и {email, password}.
    assert client.post(
        "/api/auth/login", json={"telegram_id": OWNER, "password": PASSWORD}
    ).status_code == 200
    assert client.post(
        "/api/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
    ).status_code == 200

    assert client.post(
        "/api/auth/login", json={"login": "nobody@example.com", "password": PASSWORD}
    ).status_code == 401
    assert client.post(
        "/api/auth/login", json={"password": PASSWORD}
    ).status_code == 400


def test_legacy_account_without_email_logs_in_by_id(client, seeded) -> None:
    with sqlite3.connect(seeded["path"]) as conn:
        conn.execute(
            "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) "
            "VALUES (?, ?, ?)",
            (STRANGER + 1, portal.hash_password(PASSWORD), 1),
        )
    assert login(client, STRANGER + 1).status_code == 200
    me = client.get("/api/auth/me").json()
    assert me["telegram_id"] == STRANGER + 1
    assert me["email"] is None


def test_me_without_cookie(client) -> None:
    data = client.get("/api/auth/me").json()
    assert data["authenticated"] is False
    assert data["orgs"] == []


def test_login_wrong_password_and_logout(client) -> None:
    assert login(client, OWNER, "wrong123").status_code == 401
    assert client.get("/api/auth/me").json()["authenticated"] is False

    assert login(client, OWNER).status_code == 200
    me = client.get("/api/auth/me").json()
    assert me["authenticated"] is True
    assert me["active_org_id"] is not None
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").json()["authenticated"] is False


def test_owner_sees_only_org_data(client, seeded) -> None:
    assert login(client, OWNER).status_code == 200

    me = client.get("/api/auth/me").json()
    assert me["active_org_id"] == seeded["org_id"]
    assert me["role_key"] == "owner"
    assert me["orgs"][0]["chats_total"] == 1

    dashboard = client.get("/api/dashboard").json()
    assert dashboard["scoped"] is True
    assert dashboard["kpis"]["chats_total"] == 1
    assert dashboard["kpis"]["events_total"] == 1

    chats = client.get("/api/chats").json()
    assert [item["chat_id"] for item in chats["items"]] == [ORG_CHAT]
    assert client.get(f"/api/chats/{FOREIGN_CHAT}").status_code == 404
    assert client.get(f"/api/chats/{ORG_CHAT}").status_code == 200

    events = client.get("/api/events").json()
    assert events["total"] == 1
    assert events["items"][0]["chat_id"] == ORG_CHAT


# --- Коды подключения ---------------------------------------------------


def test_redeem_connect_code_after_register(client, seeded) -> None:
    assert login(client, OWNER).status_code == 200
    response = client.post("/api/auth/redeem", json={"code": seeded["connect"]})
    assert response.status_code == 200
    payload = response.json()
    assert payload["active_org_id"] == seeded["org_id"]
    assert payload["role_key"] == "owner"
    assert payload["redeemed"]["org"]["id"] == seeded["org_id"]

    again = client.post("/api/auth/redeem", json={"code": seeded["connect"]})
    assert again.status_code == 400


def test_redeem_invite_code_grants_viewer(client, seeded) -> None:
    assert login(client, INVITEE).status_code == 200
    response = client.post("/api/auth/redeem", json={"code": seeded["invite"]})
    assert response.status_code == 200
    assert response.json()["role_key"] == "viewer"

    permissions = response.json()["permissions"]
    assert portal.PERM_DASHBOARD in permissions
    assert portal.PERM_SETTINGS not in permissions

    assert client.get("/api/dashboard").status_code == 200
    assert client.get(f"/api/orgs/{seeded['org_id']}/members").status_code == 403
    role = {"key": "hack", "name": "Хак", "perms": [portal.PERM_DASHBOARD]}
    assert client.post(f"/api/orgs/{seeded['org_id']}/roles", json=role).status_code == 403


def test_redeem_expired_and_unknown_code(client, seeded) -> None:
    assert login(client, INVITEE).status_code == 200
    expired = client.post("/api/auth/redeem", json={"code": seeded["expired"]})
    assert expired.status_code == 400
    assert "срок" in expired.json()["detail"]

    unknown = client.post("/api/auth/redeem", json={"code": "FFFFFFFF"})
    assert unknown.status_code == 400
    assert "не найден" in unknown.json()["detail"]


# --- Организации, роли, участники ---------------------------------------


def test_org_limit_and_switching(client, seeded) -> None:
    owner_id = INVITEE + 200
    assert register(client, owner_id).status_code == 200
    for index in range(portal.MAX_ORGS_PER_OWNER):
        created = client.post("/api/orgs", json={"name": f"Орг {index}"})
        assert created.status_code == 200
        assert created.json()["active"] is True

    over = client.post("/api/orgs", json={"name": "Лишняя"})
    assert over.status_code == 409
    assert len(client.get("/api/orgs").json()["items"]) == portal.MAX_ORGS_PER_OWNER


def test_select_foreign_org_forbidden(client, seeded) -> None:
    assert login(client, INVITEE).status_code == 200
    assert client.post(f"/api/orgs/{seeded['other_org_id']}/select").status_code == 403
    assert client.post(f"/api/orgs/{seeded['org_id']}/select").status_code == 403


def test_owner_creates_role_and_invite(client, seeded) -> None:
    assert login(client, OWNER).status_code == 200

    roles = client.get(f"/api/orgs/{seeded['org_id']}/roles").json()
    assert roles["total"] == len(portal.PRESET_ORDER)
    assert {"dashboard", "members", "codes"} <= set(roles["permissions"])
    assert {item["key"] for item in roles["presets"]} == set(portal.PRESET_ORDER)

    role = {
        "key": "moderator",
        "name": "Модератор панели",
        "perms": ["dashboard", "journal", "quarantine", "bogus"],
    }
    created = client.post(f"/api/orgs/{seeded['org_id']}/roles", json=role)
    assert created.status_code == 200
    assert created.json()["perms"] == ["dashboard", "journal", "quarantine"]

    duplicate = client.post(f"/api/orgs/{seeded['org_id']}/roles", json=role)
    assert duplicate.status_code == 400

    code = client.post(
        f"/api/orgs/{seeded['org_id']}/invite-codes",
        json={"role_key": "moderator"},
    )
    assert code.status_code == 200
    assert code.json()["kind"] == "invite"
    assert code.json()["role_key"] == "moderator"

    members = client.get(f"/api/orgs/{seeded['org_id']}/members").json()
    assert members["total"] == 1
    assert members["items"][0]["telegram_id"] == OWNER

    chats = client.get(f"/api/orgs/{seeded['org_id']}/chats").json()
    assert chats["total"] == 1
    assert client.get(f"/api/orgs/{seeded['other_org_id']}/chats").status_code == 403


def test_endpoints_require_session(client) -> None:
    assert client.get("/api/orgs").status_code == 401
    assert client.post("/api/orgs", json={"name": "x"}).status_code == 401
    assert client.post("/api/auth/redeem", json={"code": "AA"}).status_code == 401


LIVE_PAGES = (
    "dashboard",
    "journal",
    "messages",
    "quarantine",
    "rules",
    "users",
    "graph",
    "integrations",
)


def test_pages_load_live_scripts(client) -> None:
    """Каждый раздел подключает ядро live-режима и свой рендерер.

    Проверяется только разметка страниц: сам рендер идёт в браузере на
    реальной сессии портала, а API-формы покрыты тестами разделов.
    """
    for page in LIVE_PAGES:
        html = client.get(f"/{page}.html")
        assert html.status_code == 200, page
        body = html.text
        assert 'data-page="' + page + '"' in body, page
        assert "assets/js/shield-api.js" in body, page
        assert "assets/js/live-core.js" in body, page
        assert f"assets/js/live/{page}.js" in body, page
        asset = client.get(f"/assets/js/live/{page}.js")
        assert asset.status_code == 200, page
        assert "live.pages." + page in asset.text, page


# --- Переименование организации и имя профиля ----------------------------


def test_rename_org_endpoint_owner_and_foreign(client, seeded) -> None:
    """PATCH /api/orgs/{id}: владелец меняет имя, чужой тенант получает 403."""
    assert login(client, seeded["owner"]).status_code == 200

    response = client.patch(
        f"/api/orgs/{seeded['org_id']}", json={"name": "  Щит · Новый  "}
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Щит · Новый"
    names = {
        org["id"]: org["name"] for org in client.get("/api/orgs").json()["items"]
    }
    assert names[seeded["org_id"]] == "Щит · Новый"

    # Пустое имя — ошибка валидации, а не тихое переименование.
    assert client.patch(
        f"/api/orgs/{seeded['org_id']}", json={"name": "   "}
    ).status_code == 400

    # Чужой аккаунт не видит организацию и не может её переименовать.
    assert login(client, INVITEE).status_code == 200
    assert client.patch(
        f"/api/orgs/{seeded['org_id']}", json={"name": "Взлом"}
    ).status_code == 403


async def test_me_display_name_comes_from_telegram_profile(client, db, seeded) -> None:
    """Имя в шапке берётся из профиля, записанного ботом, а не из веб-формы."""
    await portal.touch_profile(
        db, seeded["owner"], first_name="Ирина", last_name="Соколова"
    )
    assert login(client, seeded["owner"]).status_code == 200
    me = client.get("/api/auth/me").json()
    assert me["display_name"] == "Ирина Соколова"

    # Аккаунт без профиля: поля нет/None, фронт покажет нейтральную подпись.
    assert login(client, INVITEE).status_code == 200
    assert client.get("/api/auth/me").json()["display_name"] is None


async def test_avatar_is_fresh_and_only_served_for_current_session(client, db, seeded):
    path = "/api/auth/avatar"
    photo = b"\xff\xd8\xffjpeg\xff\xd9"
    await db.execute(
        "INSERT INTO portal_avatars(telegram_id, photo, checked_at) VALUES (?, ?, ?)",
        (OWNER, photo, int(time.time())),
    )
    await db.commit()

    assert client.get(path).status_code == 401
    assert login(client, INVITEE).raise_for_status().json()["avatar_url"] is None
    assert client.get(path, params={"telegram_id": OWNER}).status_code == 204

    assert login(client, OWNER).raise_for_status().json()["avatar_url"] == path
    assert client.get("/api/auth/me").raise_for_status().json()["avatar_url"] == path
    response = client.get(path).raise_for_status()
    assert response.content == photo
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"

    await db.execute("UPDATE portal_avatars SET checked_at = checked_at - ?", (MAX_AGE_SECONDS,))
    await db.commit()
    assert client.get("/api/auth/me").raise_for_status().json()["avatar_url"] is None
    assert client.get(path).status_code == 204


async def test_avatar_optional_during_sqlite_upgrade(client, db, seeded):
    await db.execute("DROP TABLE portal_avatars")
    await db.commit()
    assert login(client, OWNER).raise_for_status().json()["avatar_url"] is None
    assert client.get("/api/auth/avatar").status_code == 204


async def test_member_names_do_not_fall_back_to_foreign_chats(client, db, seeded) -> None:
    await portal.redeem_code(db, seeded["invite"], INVITEE)
    await portal.touch_profile(db, OWNER, first_name="Ирина", last_name="Соколова")
    await portal.link_chat(db, FOREIGN_CHAT, STRANGER)
    seen = Repositories.from_connection(db).seen_users
    await seen.touch(FOREIGN_CHAT, INVITEE, full_name="Чужое имя", now=200)
    path = f"/api/orgs/{seeded['org_id']}/members"
    assert login(client, OWNER).status_code == 200

    def members():
        items = client.get(path).raise_for_status().json()["items"]
        return {item["telegram_id"]: item for item in items}

    assert members()[OWNER]["display_name"] == "Ирина Соколова"
    assert members()[INVITEE]["display_name"] is None
    await seen.touch(ORG_CHAT, INVITEE, full_name="Участник", now=100)
    assert members()[INVITEE]["display_name"] == "Участник"
