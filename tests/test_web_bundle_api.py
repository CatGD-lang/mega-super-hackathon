"""HTTP-API дашборда поверх контракта ``StoreBundle``: паритет с ``web/app.py``.

Проверяется второй путь к данным — ``web/api_bundle.py`` (порт
``store``/``portal``/``analytics``) на тех же формах, что у SQLite-эталона:

* паритет JSON: одинаковые запросы к legacy-приложению (``web.app.create_app``)
  и к bundle-приложению дают одинаковые тела (кроме служебных полей —
  ``database``/``backend``/``generated_at``/``next_cursor``);
* сценарии портала: регистрация, вход, организации, код приглашения, права;
* ``bundle is None`` и упавший бэкенд (``Unavailable``) -> 503, а не 500;
* курсорная пагинация доводит список до конца без дублей;
* при заданном ``SHIELD_PG_DSN`` — те же чтения на PG-бандле (org-скоупинг).

Оба приложения ходят в один и тот же временный файл БД, поэтому сравнение
честное: наполнение сделано через контракт (``bundle.store``/``bundle.portal``),
а legacy-приложение читает тот же файл своим путём (``web.db_api``).
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiosqlite
import pytest
import pytest_asyncio

pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
pytest.importorskip("httpx", reason="клиент API требует httpx: web/requirements.txt")

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.db.contract.errors import Unavailable  # noqa: E402
from app.db.factory import create_store  # noqa: E402
from app.services import portal  # noqa: E402
from tests.pg_support import PG_DSN, RESET_TABLES, PgRaw, available  # noqa: E402
from web.api_bundle import SESSION_COOKIE, UNAVAILABLE_DETAIL, bundle_router  # noqa: E402
from web.app import create_app  # noqa: E402

ORG_CHAT = -100111
FOREIGN_CHAT = -100222
THIRD_CHAT = -100333
OWNER = 101
INVITEE = 202
STRANGER = 909
MEMBER = 555
PASSWORD = "secret123"

#: Поля, которые у двух приложений заведомо разные (или есть только у одного).
VOLATILE_KEYS = frozenset({"database", "backend", "generated_at", "next_cursor", "total_source"})


# --- Приложения и наполнение --------------------------------------------------


def app_with_bundle(bundle: Any) -> FastAPI:
    """Собрать приложение из роутера контракта (так его подключит ``web/app.py``)."""
    app = FastAPI(title="Phylax Chat Manager API", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.bundle = bundle
    app.include_router(bundle_router())
    return app


async def seed_bundle(bundle: Any) -> dict[str, Any]:
    """Наполнить бандл как ``tests/test_web_auth.py``: два чата, события, портал."""
    store = bundle.store
    base = int(time.time())  # свежие метки: /api/dashboard считает окно от «сейчас»
    for chat_id, title in (
        (ORG_CHAT, "Орг-чат"),
        (FOREIGN_CHAT, "Чужой чат"),
        (THIRD_CHAT, "Третий чат"),
    ):
        await store.chats.get_or_create(chat_id, title=title, now=base - 1000)
    await store.filters.upsert(ORG_CHAT, "keywords", weight=1.2, threshold=40)
    await store.chats.update(ORG_CHAT, mode="auto")
    await store.seen_users.touch(
        ORG_CHAT, MEMBER, username="ivan", full_name="Иван", now=base - 900
    )
    await store.warnings.add(ORG_CHAT, MEMBER, reason="спам", now=base - 800)
    block = await store.events.add(
        ORG_CHAT,
        verdict="block",
        score=88,
        findings=[
            {"rule_id": "recruit_phone", "category": "RECRUITMENT", "score": 88},
            {"rule_id": "link_tme", "category": "SCAM", "score": 60},
        ],
        rule_id="recruit_phone",
        action="delete,ban",
        now=base - 700,
    )
    await store.events.add(
        ORG_CHAT,
        verdict="review",
        score=45,
        findings=[{"rule_id": "spam_ad", "category": "SPAM", "score": 45}],
        rule_id="spam_ad",
        now=base - 600,
    )
    await store.events.add(ORG_CHAT, verdict="allow", score=0, now=base - 500)
    await store.events.add(
        FOREIGN_CHAT, verdict="review", score=40, rule_id="spam_ad", now=base - 450
    )
    await store.punishments.add(
        ORG_CHAT, MEMBER, "mute", source="auto", event_id=block, now=base - 400
    )

    await bundle.portal.register_account(OWNER, f"owner{OWNER}@example.com", PASSWORD)
    org = await bundle.portal.create_org(OWNER, name="Щит · Университет")
    await bundle.portal.link_chat(ORG_CHAT, OWNER)
    await bundle.portal.register_account(INVITEE, f"invitee{INVITEE}@example.com", PASSWORD)
    await bundle.portal.register_account(STRANGER, f"stranger{STRANGER}@example.com", PASSWORD)
    other = await bundle.portal.create_org(STRANGER, name="Чужая")
    connect = await bundle.portal.create_connect_code(int(org["id"]), OWNER)
    invite = await bundle.portal.create_invite_code(int(org["id"]), OWNER, "viewer")
    return {
        "org_id": int(org["id"]),
        "other_org_id": int(other["id"]),
        "connect": str(connect["code"]),
        "invite": str(invite["code"]),
        "block": block,
    }


@pytest_asyncio.fixture
async def env(tmp_path) -> AsyncIterator[dict[str, Any]]:
    """Временная SQLite-БД с наполнением и открытый ``StoreBundle`` по ней."""
    path = tmp_path / "bundle_api.db"
    bundle = await create_store(backend="sqlite", sqlite_path=path)
    info = await seed_bundle(bundle)
    try:
        yield {"bundle": bundle, "path": path, **info}
    finally:
        await bundle.close()


@asynccontextmanager
async def make_client(app: Any) -> AsyncIterator[AsyncClient]:
    """Клиент к ASGI-приложению в текущем event loop (сеть и потоки не нужны)."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def client(env) -> AsyncIterator[AsyncClient]:
    """Клиент bundle-приложения (своя cookie-банка)."""
    async with make_client(app_with_bundle(env["bundle"])) as opened:
        yield opened


@pytest_asyncio.fixture
async def legacy(env) -> AsyncIterator[AsyncClient]:
    """Клиент эталонного приложения по тому же файлу БД."""
    async with make_client(create_app(env["path"])) as opened:
        yield opened


@pytest_asyncio.fixture
async def owner_pair(legacy, client) -> tuple[AsyncClient, AsyncClient]:
    for opened in (legacy, client):
        (await login(opened, OWNER)).raise_for_status()
    return legacy, client


@pytest_asyncio.fixture
async def owner_client(client) -> AsyncClient:
    (await login(client, OWNER)).raise_for_status()
    return client


# --- Помощники ----------------------------------------------------------------


def clean(payload: Any) -> Any:
    """Убрать служебные поля, которые у двух приложений заведомо разные."""
    if isinstance(payload, dict):
        return {key: clean(value) for key, value in payload.items() if key not in VOLATILE_KEYS}
    if isinstance(payload, list):
        return [clean(item) for item in payload]
    return payload


async def assert_parity(
    legacy: AsyncClient, client: AsyncClient, path: str, **params: Any
) -> dict[str, Any]:
    """Сравнить ответы эталона и bundle-роутера на одном и том же GET."""
    left = await legacy.get(path, params=params or None)
    right = await client.get(path, params=params or None)
    assert (left.status_code, right.status_code) == (200, 200), (
        path,
        left.status_code,
        right.status_code,
        left.text,
        right.text,
    )
    assert clean(left.json()) == clean(right.json()), path
    return right.json()


async def login(client: AsyncClient, telegram_id: int, password: str = PASSWORD):
    """Вход существующего аккаунта (ставит cookie сессии в клиент)."""
    return await client.post(
        "/api/auth/login", json={"telegram_id": telegram_id, "password": password}
    )


async def register(
    client: AsyncClient,
    telegram_id: int,
    password: str = PASSWORD,
    email: str | None = None,
):
    """Регистрация нового аккаунта (ставит cookie сессии в клиент)."""
    return await client.post(
        "/api/auth/register",
        json={
            "telegram_id": telegram_id,
            "email": email if email is not None else f"user{telegram_id}@example.com",
            "password": password,
        },
    )


# --- Паритет чтения с эталоном ------------------------------------------------


async def test_health_parity(legacy, client) -> None:
    """Счётчики таблиц те же; ``database``/``backend`` — подпись бандла."""
    data = await assert_parity(legacy, client, "/api/health")
    assert data["backend"] == "sqlite"
    assert data["database"] == "sqlite"
    assert data["tables"]["chats"] == 3
    assert data["tables"]["events"] == 4


async def test_chats_parity_guest(legacy, client) -> None:
    """Глобальный обзор без входа недоступен на обоих роутерах."""
    for opened in (legacy, client):
        for path in ("/api/chats", "/api/dashboard", "/api/events"):
            assert (await opened.get(path)).status_code == 401


async def test_chats_parity_owner(owner_pair) -> None:
    data = await assert_parity(*owner_pair, "/api/chats")
    assert data["total"] == 1
    org_chat = data["items"][0]
    assert org_chat["chat_id"] == ORG_CHAT
    assert org_chat["enabled"] is True
    assert org_chat["events_total"] == 3
    assert org_chat["blocks_total"] == 1
    assert org_chat["quarantine_open"] == 1


async def test_chat_detail_parity(owner_pair) -> None:
    """Карточка чата: настройки, фильтры, правила — один в один."""
    data = await assert_parity(*owner_pair, f"/api/chats/{ORG_CHAT}")
    assert data["mode"] == "auto"
    assert [item["detector"] for item in data["filters"]] == ["keywords"]
    assert data["filters"][0]["weight"] == 1.2


async def test_chat_detail_404_parity(owner_pair) -> None:
    """Несуществующий чат — 404 в обоих приложениях."""
    legacy, client = owner_pair
    assert (await legacy.get("/api/chats/42")).status_code == 404
    missing = await client.get("/api/chats/42")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "чат не найден"


async def test_events_parity(owner_pair) -> None:
    """Журнал инцидентов: те же элементы, метки вердиктов и категории."""
    data = await assert_parity(*owner_pair, "/api/events")
    assert data["total"] == 3
    assert len(data["items"]) == 3
    blocked = await assert_parity(*owner_pair, "/api/events", verdict="block")
    assert blocked["total"] == 1
    assert blocked["items"][0]["categories"] == ["RECRUITMENT", "SCAM"]
    assert blocked["items"][0]["verdict_label"] == "Заблокировано"


async def test_events_offset_parity(owner_pair) -> None:
    """Старый ``offset`` продолжает работать: он превращается в курсор ``o:<n>``."""
    data = await assert_parity(*owner_pair, "/api/events", limit=1, offset=1)
    assert data["total"] == 3
    assert len(data["items"]) == 1


async def test_events_reject_bad_verdict(client) -> None:
    """Валидация ``verdict`` не ослаблена: мусор -> 422."""
    response = await client.get("/api/events", params={"verdict": "nope"})
    assert response.status_code == 422


async def test_quarantine_parity(owner_pair) -> None:
    """Очередь карантина: ``open`` вместо ``total``, но форма та же."""
    data = await assert_parity(*owner_pair, "/api/quarantine")
    assert data["open"] == 1
    assert len(data["items"]) == 1


async def test_moderation_labels_preserve_codes(env, owner_pair) -> None:
    store = env["bundle"].store
    await store.events.add(
        ORG_CHAT, verdict="review", score=40, rule_id="link_deny",
        findings=[{"rule_id": "link_deny", "category": "SUSPICIOUS"}],
        action="delete+notify_admins",
    )
    await store.events.add(
        ORG_CHAT, verdict="block", score=0, rule_id="manual_mute", action="manual:mute",
    )
    journal = await assert_parity(*owner_pair, "/api/events", rule_id="manual_mute")
    assert journal["total"] == 1
    item = journal["items"][0]
    assert item["action"] == "manual:mute"
    assert item["action_label"] == "Решение модератора: запрет писать в чат"
    assert item["rule_title"] == "Решение модератора"

    quarantine = await assert_parity(*owner_pair, "/api/quarantine")
    item = next(row for row in quarantine["items"] if row["rule_id"] == "link_deny")
    assert item["action"] == "delete+notify_admins"
    assert item["action_label"] == "Удаление сообщения, Уведомление администраторов"
    assert item["rule_title"] == "Ссылка из чёрного списка"

    rules = await assert_parity(*owner_pair, "/api/rules", chat_id=ORG_CHAT)
    assert any(rule["title"] == item["rule_title"] for rule in rules["top_rules"])


async def test_dashboard_parity(owner_pair) -> None:
    """KPI/график/вердикты/категории: только активная организация."""
    data = await assert_parity(*owner_pair, "/api/dashboard")
    assert data["scoped"] is True
    assert data["kpis"]["chats_total"] == 1
    assert data["kpis"]["events_total"] == 3
    assert data["verdicts"]["block"] == 1
    assert data["verdicts"]["review"] == 1


async def test_dashboard_days_parity(owner_pair) -> None:
    """Окно ``days`` проходит в контракт без искажений."""
    data = await assert_parity(*owner_pair, "/api/dashboard", days=7)
    assert data["days"] == 7
    assert len(data["daily"]) == 8


async def test_rules_parity(owner_pair) -> None:
    """Правила: фильтры чата, топ сработавших правил и метаданные каталога."""
    data = await assert_parity(*owner_pair, "/api/rules", chat_id=ORG_CHAT)
    assert data["chat_id"] == ORG_CHAT
    assert [item["detector"] for item in data["filters"]] == ["keywords"]
    assert {item["rule_id"] for item in data["top_rules"]} == {"recruit_phone", "spam_ad"}
    assert data["catalog_size"] > 0


async def test_graph_parity(owner_pair) -> None:
    """Граф связей «правило -> категория» строится одинаково."""
    data = await assert_parity(*owner_pair, "/api/graph", chat_id=ORG_CHAT)
    assert data["node_count"] > 0
    assert {node["type"] for node in data["nodes"]} <= {"rule", "category"}
    assert data["edge_count"] == len(data["edges"])
    assert data["sample_size"] == 3  # Includes the check with no findings.
    assert sum(edge["weight"] for edge in data["edges"]) == 3
    assert (await assert_parity(*owner_pair, "/api/graph", limit=1))["edges"] == []
    foreign = await assert_parity(*owner_pair, "/api/graph", chat_id=FOREIGN_CHAT)
    assert foreign["sample_size"] == 0


async def test_graph_rule_titles_preserve_ids_and_fall_back(env, owner_pair) -> None:
    await env["bundle"].store.events.add(
        ORG_CHAT, verdict="review", score=40, findings=[
            {"rule_id": "recr_invite_link", "category": "RECRUITMENT", "score": 40},
            {"rule_id": "old_rule", "category": "SPAM", "score": 40},
        ],
    )
    data = await assert_parity(*owner_pair, "/api/graph", chat_id=ORG_CHAT, limit=1)
    assert data["sample_size"] == 1
    rules = {node["id"]: node for node in data["nodes"] if node["type"] == "rule"}
    assert rules["rule:recr_invite_link"]["label"] == "recr_invite_link"
    assert rules["rule:recr_invite_link"]["title"] == "Инвайт-ссылка Telegram"
    assert rules["rule:old_rule"]["label"] == "old_rule"
    assert rules["rule:old_rule"]["title"] == "Правило без описания"


async def test_users_parity(owner_pair) -> None:
    """Участники чата: счётчики активных наказаний совпадают."""
    data = await assert_parity(*owner_pair, "/api/users", chat_id=ORG_CHAT)
    assert data["total"] == 1
    assert data["items"][0]["user_id"] == MEMBER
    assert data["items"][0]["warnings_active"] == 1
    assert data["items"][0]["punishments_active"] == 1


async def test_punishments_parity(owner_pair) -> None:
    """Реестр наказаний: та же запись, тот же порядок."""
    data = await assert_parity(*owner_pair, "/api/punishments", chat_id=ORG_CHAT)
    assert data["total"] == 1
    assert data["items"][0]["kind"] == "mute"


async def test_org_chats_parity_owner(env) -> None:
    """Чаты организации для владельца: ровно один привязанный чат."""
    async with make_client(app_with_bundle(env["bundle"])) as mine:
        async with make_client(create_app(env["path"])) as theirs:
            assert (await login(mine, OWNER)).status_code == 200
            assert (await login(theirs, OWNER)).status_code == 200
            data = await assert_parity(theirs, mine, f"/api/orgs/{env['org_id']}/chats")
    assert data["total"] == 1
    assert data["items"][0]["chat_id"] == ORG_CHAT


# --- Портал: аккаунт, организации, права -------------------------------------


async def test_register_starts_empty(client) -> None:
    """Новый аккаунт: cookie есть, организаций нет, данные пустые, но ``scoped``."""
    assert (await register(client, 777)).status_code == 200
    assert SESSION_COOKIE in client.cookies
    me = (await client.get("/api/auth/me")).json()
    assert me == {
        "authenticated": True,
        "telegram_id": 777,
        "email": "user777@example.com",
        "orgs": [],
        "active_org_id": None,
        "role_key": None,
        "permissions": [],
    }
    dashboard = (await client.get("/api/dashboard")).json()
    assert dashboard["scoped"] is True
    assert dashboard["kpis"]["chats_total"] == 0
    assert dashboard["kpis"]["events_total"] == 0
    assert (await client.get("/api/chats")).json()["total"] == 0
    assert (await client.get("/api/events")).json()["total"] == 0


async def test_register_duplicate_and_weak(client) -> None:
    """Слабый пароль/битый email — 400, занятый telegram_id/email — 409."""
    assert (await register(client, 778, "short1")).status_code == 400
    assert (await register(client, 778, email="not-an-email")).status_code == 400
    assert (await register(client, OWNER)).status_code == 409
    # Тот же email, что у OWNER, но другой telegram_id — тоже 409.
    duplicate = await register(client, 779, email=f"owner{OWNER}@example.com")
    assert duplicate.status_code == 409
    assert "email" in duplicate.json()["detail"].lower()


async def test_login_and_me(client, env) -> None:
    """Вход владельца: активная организация, роль и полный набор прав."""
    response = await login(client, OWNER)
    assert response.status_code == 200
    payload = response.json()
    assert payload["authenticated"] is True
    assert payload["telegram_id"] == OWNER
    assert payload["email"] == f"owner{OWNER}@example.com"
    assert [org["id"] for org in payload["orgs"]] == [env["org_id"]]
    assert payload["active_org_id"] == env["org_id"]
    assert payload["role_key"] == "owner"
    assert set(portal.ALL_PERMS) <= set(payload["permissions"])
    me = (await client.get("/api/auth/me")).json()
    assert me["telegram_id"] == OWNER
    assert me["email"] == f"owner{OWNER}@example.com"


async def test_login_by_email_and_legacy_payload(client) -> None:
    """``login`` принимает email и Telegram ID; старые поля тоже работают."""
    by_email = await client.post(
        "/api/auth/login",
        json={"login": f" OWNER{OWNER}@example.com ", "password": PASSWORD},
    )
    assert by_email.status_code == 200
    assert by_email.json()["telegram_id"] == OWNER

    by_id = await client.post(
        "/api/auth/login", json={"login": str(OWNER), "password": PASSWORD}
    )
    assert by_id.status_code == 200

    legacy_email = await client.post(
        "/api/auth/login",
        json={"email": f"owner{OWNER}@example.com", "password": PASSWORD},
    )
    assert legacy_email.status_code == 200

    unknown = await client.post(
        "/api/auth/login", json={"login": "nobody@example.com", "password": PASSWORD}
    )
    assert unknown.status_code == 401

    missing = await client.post("/api/auth/login", json={"password": PASSWORD})
    assert missing.status_code == 400


async def test_legacy_account_without_email_logs_in_by_id(client, env) -> None:
    """Старый аккаунт без email входит по Telegram ID; в ``me`` — ``email: None``."""
    async with aiosqlite.connect(env["path"]) as conn:
        await conn.execute(
            "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) "
            "SELECT ?, password_hash, ? FROM portal_accounts WHERE telegram_id = ?",
            (MEMBER, int(time.time()), OWNER),
        )
        await conn.commit()
    response = await login(client, MEMBER)
    assert response.status_code == 200
    assert response.json()["email"] is None
    me = (await client.get("/api/auth/me")).json()
    assert me["email"] is None
    assert me["telegram_id"] == MEMBER


async def test_login_bad_credentials(client) -> None:
    """Неверный пароль — 401 ``неверный id или пароль``."""
    response = await login(client, OWNER, "wrongpass1")
    assert response.status_code == 401
    assert "неверный" in response.json()["detail"]


async def test_me_guest(client) -> None:
    """Без cookie ``/api/auth/me`` отвечает гостем, а не ошибкой."""
    data = (await client.get("/api/auth/me")).json()
    assert data == {"authenticated": False, "telegram_id": None, "email": None, "orgs": []}


async def test_logout_clears_session(client) -> None:
    """Выход гасит сессию: последующие запросы к порталу — 401."""
    assert (await login(client, OWNER)).status_code == 200
    assert (await client.post("/api/auth/logout")).json() == {"authenticated": False}
    assert (await client.get("/api/orgs")).status_code == 401
    assert (await client.get("/api/auth/me")).json()["authenticated"] is False
    # Чтение без сессии снова работает как глобальный обзор демо-сайта.
    assert (await client.get("/api/chats")).status_code == 401


async def test_org_endpoints_require_session(client) -> None:
    """Все эндпоинты портала без cookie — 401 ``нужен вход на сайт``."""
    for path in ("/api/orgs", "/api/orgs/1/members", "/api/orgs/1/roles"):
        response = await client.get(path)
        assert response.status_code == 401, path
        assert response.json()["detail"] == "нужен вход на сайт"
    created = await client.post("/api/orgs", json={"name": "Без входа"})
    assert created.status_code == 401
    redeemed = await client.post("/api/auth/redeem", json={"code": "AAAA"})
    assert redeemed.status_code == 401


async def test_create_org_and_select(client) -> None:
    """Новая организация становится активной и видна в ``/api/orgs``."""
    assert (await register(client, 888)).status_code == 200
    created = (await client.post("/api/orgs", json={"name": "Новая"})).json()
    assert created["active"] is True
    assert created["name"] == "Новая"
    orgs = (await client.get("/api/orgs")).json()
    assert orgs["total"] == 1
    assert orgs["items"][0]["id"] == created["id"]
    me = (await client.get("/api/auth/me")).json()
    assert me["active_org_id"] == created["id"]
    assert me["role_key"] == "owner"
    # Повторный выбор той же организации просто переустанавливает активную.
    selected = await client.post(f"/api/orgs/{created['id']}/select")
    assert selected.status_code == 200
    assert selected.json()["active_org_id"] == created["id"]


async def test_members_and_roles(client, env) -> None:
    """Владелец видит участников и справочник ролей/прав."""
    assert (await login(client, OWNER)).status_code == 200
    members = (await client.get(f"/api/orgs/{env['org_id']}/members")).json()
    assert members["total"] == 1
    assert members["items"][0]["telegram_id"] == OWNER
    assert members["items"][0]["role_key"] == "owner"
    roles = (await client.get(f"/api/orgs/{env['org_id']}/roles")).json()
    assert roles["total"] == len(portal.PRESET_ORDER)
    assert roles["permissions"] == list(portal.ALL_PERMS)
    assert [preset["key"] for preset in roles["presets"]] == list(portal.PRESET_ORDER)


async def test_create_role(client, env) -> None:
    """Своя роль: создаётся, дубль и нелатинский ключ — 400."""
    assert (await login(client, OWNER)).status_code == 200
    url = f"/api/orgs/{env['org_id']}/roles"
    created = await client.post(
        url, json={"key": "moder", "name": "Модератор", "perms": ["dashboard", "journal"]}
    )
    assert created.status_code == 200
    assert created.json()["key"] == "moder"
    assert created.json()["perms"] == ["dashboard", "journal"]
    roles = (await client.get(url)).json()
    assert "moder" in {item["key"] for item in roles["items"]}
    duplicate = await client.post(url, json={"key": "moder", "name": "Дубль", "perms": ["chats"]})
    assert duplicate.status_code == 400
    bad_key = await client.post(url, json={"key": "bad key!", "perms": ["chats"]})
    assert bad_key.status_code == 400
    no_perms = await client.post(url, json={"key": "empty", "perms": []})
    assert no_perms.status_code == 400


async def test_foreign_org_forbidden(client, env) -> None:
    """Чужая организация: 403 и на чтение участников, и на выбор."""
    assert (await login(client, OWNER)).status_code == 200
    members = await client.get(f"/api/orgs/{env['other_org_id']}/members")
    assert members.status_code == 403
    assert members.json()["detail"] == "нет доступа к организации"
    selected = await client.post(f"/api/orgs/{env['other_org_id']}/select")
    assert selected.status_code == 403


async def test_invite_and_redeem_flow(client, env) -> None:
    """Приглашение: роль наблюдателя, только данные организации, код одноразовый."""
    assert (await login(client, INVITEE)).status_code == 200
    redeemed = await client.post("/api/auth/redeem", json={"code": env["invite"]})
    assert redeemed.status_code == 200
    payload = redeemed.json()
    assert payload["active_org_id"] == env["org_id"]
    assert payload["role_key"] == "viewer"
    assert payload["permissions"] == list(portal.PRESETS["viewer"]["perms"])
    assert payload["redeemed"]["org"]["id"] == env["org_id"]
    chats = (await client.get("/api/chats")).json()
    assert chats["total"] == 1
    assert chats["items"][0]["chat_id"] == ORG_CHAT
    events = (await client.get("/api/events")).json()
    assert events["total"] == 3
    assert {item["chat_id"] for item in events["items"]} == {ORG_CHAT}
    reused = await client.post("/api/auth/redeem", json={"code": env["invite"]})
    assert reused.status_code == 400
    unknown = await client.post("/api/auth/redeem", json={"code": "ZZZZZZZZ"})
    assert unknown.status_code == 400


async def test_viewer_missing_permission_403(client, env) -> None:
    """Наблюдателю закрыты карантин, правила, граф, участники и наказания."""
    assert (await login(client, INVITEE)).status_code == 200
    assert (await client.post("/api/auth/redeem", json={"code": env["invite"]})).status_code == 200
    for path in ("/api/quarantine", "/api/rules", "/api/graph", "/api/users", "/api/punishments"):
        response = await client.get(path)
        assert response.status_code == 403, path
        assert response.json()["detail"] == "недостаточно прав"
    assert (await client.get("/api/dashboard")).status_code == 200
    assert (await client.get("/api/chats")).status_code == 200
    assert (await client.get(f"/api/chats/{ORG_CHAT}")).status_code == 200


async def test_owner_sees_only_own_org(client, env) -> None:
    """Владелец видит только свой чат: чужие события и чаты не протекают."""
    assert (await login(client, OWNER)).status_code == 200
    chats = (await client.get("/api/chats")).json()
    assert [item["chat_id"] for item in chats["items"]] == [ORG_CHAT]
    events = (await client.get("/api/events")).json()
    assert events["total"] == 3
    assert (await client.get(f"/api/chats/{FOREIGN_CHAT}")).status_code == 404
    dashboard = (await client.get("/api/dashboard")).json()
    assert dashboard["scoped"] is True
    assert dashboard["kpis"]["chats_total"] == 1


# --- Курсорная пагинация ------------------------------------------------------


async def test_cursor_pagination_chats(owner_client, env) -> None:
    """``limit=1`` + ``next_cursor`` доходит до конца без дублей и пропусков."""
    await env["bundle"].portal.link_chat(THIRD_CHAT, OWNER)
    seen: list[int] = []
    cursor: str | None = None
    for _ in range(10):
        params: dict[str, Any] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        response = await owner_client.get("/api/chats", params=params)
        assert response.status_code == 200
        data = response.json()
        assert len(data["items"]) <= 1
        seen.extend(int(item["chat_id"]) for item in data["items"])
        cursor = data["next_cursor"]
        if not cursor:
            break
    else:  # pragma: no cover - защита от зацикливания курсора
        raise AssertionError("курсор не закончился за 10 страниц")
    assert seen == [THIRD_CHAT, ORG_CHAT]
    assert len(seen) == len(set(seen))


async def test_cursor_pagination_events(owner_client) -> None:
    """События листаются курсором: страницы не пересекаются, конец — ``None``."""
    seen: list[int] = []
    cursor: str | None = None
    for _ in range(10):
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        data = (await owner_client.get("/api/events", params=params)).json()
        seen.extend(int(item["id"]) for item in data["items"])
        cursor = data["next_cursor"]
        if not cursor:
            break
    else:  # pragma: no cover - защита от зацикливания курсора
        raise AssertionError("курсор не закончился за 10 страниц")
    assert len(seen) == 3
    assert len(seen) == len(set(seen))


async def test_quarantine_cursor_passthrough(owner_client, env) -> None:
    """Карантин принимает ``cursor`` и отдаёт ``next_cursor`` без дублей.

    Глубокая проверка листания — на ``/api/chats`` и ``/api/events``. Здесь
    важно, что роутер пробрасывает opaque-курсор в бандл и не ломает форму
    ответа: SQLite-аналитика режет ``LIMIT`` до слайса, поэтому вторая
    страница у неё пустая (ограничение ``app/db/sqlite_store.py``, не роутера),
    а ключевой (keyset) курсор PG листает полноценно.
    """
    await env["bundle"].store.events.add(ORG_CHAT, verdict="review", score=47)
    page = (await owner_client.get("/api/quarantine", params={"limit": 1})).json()
    assert len(page["items"]) == 1
    assert page["next_cursor"] is None or isinstance(page["next_cursor"], str)
    if page["next_cursor"]:
        second = (
            await owner_client.get("/api/quarantine", params={"cursor": page["next_cursor"]})
        ).json()
        first_ids = {item["id"] for item in page["items"]}
        assert not first_ids & {item["id"] for item in second["items"]}
    full = (await owner_client.get("/api/quarantine")).json()
    assert len(full["items"]) == 2
    assert len({item["id"] for item in full["items"]}) == 2


async def test_cursor_pagination_users(owner_client) -> None:
    """Люди: одна страница, ``next_cursor=None`` — конец списка сразу."""
    data = (await owner_client.get("/api/users", params={"limit": 1})).json()
    assert [item["user_id"] for item in data["items"]] == [MEMBER]
    assert data["next_cursor"] is None


async def test_events_ignore_garbage_cursor(owner_client) -> None:
    """Мусорный курсор трактуется как «с начала», а не даёт 500."""
    response = await owner_client.get("/api/events", params={"cursor": "не-курсор"})
    assert response.status_code == 200
    assert response.json()["total"] == 3


# --- Деградация: нет бандла / лёг бэкенд --------------------------------------


class _DownPortal:
    """Портал упавшего бэкенда: любой вызов -> ``Unavailable``."""

    async def resolve_session(self, token: str, *, now: int | None = None) -> Any:
        raise Unavailable("PostgreSQL недоступен")


class _DownAnalytics:
    """Аналитика упавшего бэкенда."""

    async def get_health(self) -> Any:
        raise Unavailable("PostgreSQL недоступен")


class _DownBundle:
    """Бандл, у которого «лёг» весь PostgreSQL."""

    backend = "pg"
    store = None
    portal = _DownPortal()
    analytics = _DownAnalytics()


async def test_bundle_missing_503() -> None:
    """Приложение без ``app.state.bundle`` отвечает 503, а не падает."""
    app = FastAPI()
    app.include_router(bundle_router())
    async with make_client(app) as client:
        health = await client.get("/api/health")
        assert health.status_code == 503
        assert health.json()["detail"] == "хранилище данных не подключено"
        assert (await client.get("/api/chats")).status_code == 503
        assert (await client.get("/api/orgs")).status_code == 503


async def test_backend_unavailable_503() -> None:
    """``Unavailable`` из контракта — 503 с понятным ``detail``, никогда 500."""
    async with make_client(app_with_bundle(_DownBundle())) as client:
        health = await client.get("/api/health")
        assert health.status_code == 503
        assert health.json()["detail"] == UNAVAILABLE_DETAIL
        chats = await client.get("/api/chats")
        assert chats.status_code == 503
        assert chats.json()["detail"] == UNAVAILABLE_DETAIL


async def test_session_cookie_flags(client) -> None:
    """Cookie сессии — ``HttpOnly`` + ``SameSite=lax``, как у ``web.security``."""
    response = await register(client, 999)
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie


async def test_secure_cookie_flag(env) -> None:
    """``bundle_router(secure=True)`` ставит ``Secure`` (HTTPS-деплой)."""
    app = FastAPI()
    app.state.bundle = env["bundle"]
    app.include_router(bundle_router(secure=True))
    async with make_client(app) as client:
        response = await register(client, 4040)
    assert response.status_code == 200
    assert "Secure" in response.headers["set-cookie"]


# --- PostgreSQL: те же чтения на боевом бэкенде ------------------------------

pg_ready = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")


async def seed_pg(bundle: Any, raw: PgRaw) -> dict[str, Any]:
    """Наполнить PG-базу тем же набором данных, что и SQLite в ``seed_bundle``.

    Аккаунты и чаты создаются через портал/стор, а организация и членство —
    прямым SQL-ом: так тест не зависит от веб-сценария создания организации
    (он проверяется отдельно в ``test_pg_create_org``) и остаётся быстрым.
    Писатели контракта сами проставляют денормализованный ``org_id``
    (``app/db/pg/moderation.py``), поэтому орг-скоуплённые чтения видят свои
    строки без ручных UPDATE.
    """
    store = bundle.store
    base = int(time.time())
    for chat_id, title in (
        (ORG_CHAT, "Орг-чат"),
        (FOREIGN_CHAT, "Чужой чат"),
        (THIRD_CHAT, "Третий чат"),
    ):
        await store.chats.get_or_create(chat_id, title=title, now=base - 1000)
    await bundle.portal.register_account(OWNER, f"owner{OWNER}@example.com", PASSWORD)
    await bundle.portal.register_account(INVITEE, f"invitee{INVITEE}@example.com", PASSWORD)
    rows = await raw.fetch(
        "INSERT INTO portal_orgs(owner_telegram_id, name, created_at) "
        "VALUES ($1, $2, $3) RETURNING id",
        OWNER,
        "Щит · Университет",
        base,
    )
    org_id = int(rows[0]["id"])
    await raw.run(
        "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
        "VALUES ($1, $2, 'owner', $3)",
        org_id,
        OWNER,
        base,
    )
    await raw.run(
        "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
        "VALUES ($1, $2, 'viewer', $3)",
        org_id,
        INVITEE,
        base,
    )
    await raw.run("UPDATE chats SET org_id = $1 WHERE chat_id = $2", org_id, ORG_CHAT)

    await store.filters.upsert(ORG_CHAT, "keywords", weight=1.2, threshold=40)
    await store.chats.update(ORG_CHAT, mode="auto")
    await store.seen_users.touch(
        ORG_CHAT, MEMBER, username="ivan", full_name="Иван", now=base - 900
    )
    await store.warnings.add(ORG_CHAT, MEMBER, reason="спам", now=base - 800)
    block = await store.events.add(
        ORG_CHAT,
        verdict="block",
        score=88,
        findings=[
            {"rule_id": "recruit_phone", "category": "RECRUITMENT", "score": 88},
            {"rule_id": "link_tme", "category": "SCAM", "score": 60},
        ],
        rule_id="recruit_phone",
        action="delete,ban",
        now=base - 700,
    )
    await store.events.add(
        ORG_CHAT,
        verdict="review",
        score=45,
        findings=[{"rule_id": "spam_ad", "category": "SPAM", "score": 45}],
        rule_id="spam_ad",
        now=base - 600,
    )
    await store.events.add(ORG_CHAT, verdict="allow", score=0, now=base - 500)
    await store.events.add(
        FOREIGN_CHAT, verdict="review", score=40, rule_id="spam_ad", now=base - 450
    )
    await store.punishments.add(
        ORG_CHAT, MEMBER, "mute", source="auto", event_id=block, now=base - 400
    )
    invite = await bundle.portal.create_invite_code(org_id, OWNER, "viewer")
    return {"org_id": org_id, "invite": str(invite["code"]), "block": block}


async def pg_clean(raw: PgRaw) -> None:
    """Очистить таблицы через ``DELETE`` вместо ``PgRaw.reset()``.

    ``reset()`` делает ``TRUNCATE ... RESTART IDENTITY``: на этом инстансе
    (PostgreSQL 16, Windows) он идёт ~10 минут, и PG-тесты выглядят зависшими.
    ``DELETE`` по ``RESET_TABLES`` (порядок там child-first) — те же 0.1 с, и
    FK не мешают.
    """
    rows = await raw.fetch(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = current_schema() AND tablename = ANY($1::text[])",
        list(RESET_TABLES),
    )
    present = {row["tablename"] for row in rows}
    for name in RESET_TABLES:
        if name in present:
            await raw.run(f"DELETE FROM {name}")


@asynccontextmanager
async def pg_env() -> AsyncIterator[dict[str, Any]]:
    """Чистая PG-база со схемой и тем же наполнением, что в sqlite-части."""
    bundle = await create_store(backend="pg", pg_dsn=PG_DSN)
    try:
        async with PgRaw() as raw:
            await pg_clean(raw)
            info = await seed_pg(bundle, raw)
        yield {"bundle": bundle, **info}
    finally:
        await bundle.close()


@pg_ready
async def test_pg_health_reports_backend() -> None:
    """``/api/health`` на PG: подпись бэкенда и живые счётчики."""
    async with pg_env() as env:
        async with make_client(app_with_bundle(env["bundle"])) as client:
            health = (await client.get("/api/health")).json()
            assert health["backend"] == "pg"
            assert health["database"] == "postgresql"
            assert health["status"] == "ok"
            assert health["tables"]["chats"] == 3
            assert health["tables"]["events"] == 4


@pg_ready
async def test_pg_org_scoped_reads() -> None:
    """PG-бандл скоупит все чтения по активной организации сессии."""
    async with pg_env() as env:
        async with make_client(app_with_bundle(env["bundle"])) as client:
            assert (await login(client, OWNER)).status_code == 200
            chats = (await client.get("/api/chats")).json()
            assert [item["chat_id"] for item in chats["items"]] == [ORG_CHAT]
            dashboard = (await client.get("/api/dashboard")).json()
            assert dashboard["scoped"] is True
            assert dashboard["kpis"]["chats_total"] == 1
            events = (await client.get("/api/events")).json()
            assert events["total"] == 3
            assert {item["chat_id"] for item in events["items"]} == {ORG_CHAT}
            users = (await client.get("/api/users", params={"chat_id": ORG_CHAT})).json()
            assert [item["user_id"] for item in users["items"]] == [MEMBER]
            punished = (await client.get("/api/punishments", params={"chat_id": ORG_CHAT})).json()
            assert [item["kind"] for item in punished["items"]] == ["mute"]
            assert (await client.get(f"/api/chats/{FOREIGN_CHAT}")).status_code == 404


@pg_ready
async def test_pg_guest_cannot_read_dashboard() -> None:
    async with pg_env() as env:
        async with make_client(app_with_bundle(env["bundle"])) as client:
            for path in ("/api/chats", "/api/events", "/api/dashboard"):
                assert (await client.get(path)).status_code == 401


@pg_ready
async def test_pg_invite_flow_forbidden() -> None:
    """Приглашение на PG: наблюдатель получает организацию, но не права на карантин."""
    async with pg_env() as env:
        async with make_client(app_with_bundle(env["bundle"])) as client:
            assert (await login(client, INVITEE)).status_code == 200
            redeemed = await client.post("/api/auth/redeem", json={"code": env["invite"]})
            assert redeemed.status_code == 200
            assert redeemed.json()["role_key"] == "viewer"
            assert (await client.get("/api/quarantine")).status_code == 403
            assert (await client.get("/api/events")).status_code == 200
            reused = await client.post("/api/auth/redeem", json={"code": env["invite"]})
            assert reused.status_code == 400


@pg_ready
async def test_pg_create_org() -> None:
    """``POST /api/orgs`` на PG создаёт организацию и делает её активной."""
    async with pg_env() as env:
        async with make_client(app_with_bundle(env["bundle"])) as client:
            assert (await login(client, OWNER)).status_code == 200
            created = await client.post("/api/orgs", json={"name": "Вторая"})
            assert created.status_code == 200
            assert created.json()["active"] is True
