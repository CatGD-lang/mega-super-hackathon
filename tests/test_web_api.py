"""API веб-дашборда Phylax Chat Manager через TestClient (сервер не запускается).

Каждый тест получает временную БД с применённой схемой (фикстура ``db``),
заполняет её через репозитории бота и проверяет ответы ``/api/*``.
"""

from __future__ import annotations

import time

import pytest

pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
pytest.importorskip("httpx", reason="TestClient требует httpx: web/requirements.txt")

from fastapi.testclient import TestClient  # noqa: E402

from app.db.repositories import Repositories  # noqa: E402
from app.services import portal  # noqa: E402
from web.app import create_app  # noqa: E402

CHAT_ID = -1001234567890
OWNER = 101
PASSWORD = "secret123"


@pytest.fixture
async def seeded(db, tmp_path):
    """Заполнить временную БД и вернуть путь к файлу для create_app."""
    repos = Repositories.from_connection(db)
    base = int(time.time())  # свежие метки: /api/dashboard считает окно от «сейчас»
    await repos.chats.get_or_create(CHAT_ID, title="Студенты · чат", now=base - 1000)
    await portal.register_account(db, OWNER, "owner@example.com", PASSWORD)
    await portal.create_org(db, OWNER, name="Студенты")
    await portal.link_chat(db, CHAT_ID, OWNER)
    await repos.filters.upsert(CHAT_ID, "keywords", weight=1.2, threshold=40)
    await repos.chats.update(CHAT_ID, mode="auto")
    await repos.seen_users.touch(CHAT_ID, 555, username="ivan", full_name="Иван", now=base - 900)
    await repos.chat_roles.set(CHAT_ID, 555, "administrator", is_admin=True, now=base - 900)
    await repos.warnings.add(CHAT_ID, 555, reason="спам", now=base - 800)
    e_block = await repos.events.add(
        CHAT_ID,
        user_id=555,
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
    e_review = await repos.events.add(
        CHAT_ID,
        user_id=555,
        verdict="review",
        score=45,
        findings=[{"rule_id": "spam_ad", "category": "SPAM", "score": 45}],
        rule_id="spam_ad",
        now=base - 600,
    )
    await repos.events.add(CHAT_ID, verdict="allow", score=0, now=base - 500)
    await repos.punishments.add(
        CHAT_ID, 555, "mute", source="auto", event_id=e_block, now=base - 400
    )
    await db.commit()

    # Путь БД берём из соединения: он укажет на временный файл.
    cur = await db.execute("PRAGMA database_list")
    row = (await cur.fetchall())[0]
    return {"path": row["file"], "block": e_block, "review": e_review}


@pytest.fixture
def client(seeded) -> TestClient:
    return owner_client(seeded["path"])


def owner_client(path: str) -> TestClient:
    client = TestClient(create_app(path))
    client.post(
        "/api/auth/login", json={"telegram_id": OWNER, "password": PASSWORD}
    ).raise_for_status()
    return client


def test_health_reports_real_counts(client, seeded) -> None:
    data = client.get("/api/health").json()
    assert data["status"] == "ok"
    assert data["tables"]["events"] == 3
    assert data["tables"]["chats"] == 1
    assert data["tables"]["punishments"] == 1
    assert data["database"].endswith(".db")


def test_chats_list_and_detail(client) -> None:
    listing = client.get("/api/chats").json()
    assert listing["total"] == 1
    chat = listing["items"][0]
    assert chat["title"] == "Студенты · чат"
    assert chat["enabled"] is True
    assert chat["events_total"] == 3
    assert chat["blocks_total"] == 1
    assert chat["quarantine_open"] == 1

    detail = client.get(f"/api/chats/{CHAT_ID}").json()
    assert detail["mode"] == "auto"
    assert [f["detector"] for f in detail["filters"]] == ["keywords"]
    assert detail["filters"][0]["weight"] == 1.2


def test_chat_detail_404(client) -> None:
    assert client.get("/api/chats/42").status_code == 404


def test_events_filter_and_pagination(client) -> None:
    data = client.get("/api/events").json()
    assert data["total"] == 3
    assert len(data["items"]) == 3
    first = data["items"][0]
    assert first["verdict_label"] in {"Разрешено", "Карантин", "Заблокировано"}

    blocked = client.get("/api/events", params={"verdict": "block"}).json()
    assert blocked["total"] == 1
    item = blocked["items"][0]
    assert (item["user_id"], item["full_name"], item["username"]) == (555, "Иван", "ivan")
    assert item["rule_id"] == "recruit_phone"
    assert item["categories"] == ["RECRUITMENT", "SCAM"]

    page = client.get("/api/events", params={"limit": 1, "offset": 1}).json()
    assert page["total"] == 3
    assert len(page["items"]) == 1


def test_events_reject_bad_verdict(client) -> None:
    assert client.get("/api/events", params={"verdict": "nope"}).status_code == 422


def test_quarantine_open_only(client) -> None:
    data = client.get("/api/quarantine").json()
    assert data["open"] == 1
    assert data["items"][0]["verdict"] == "review"
    assert data["items"][0]["rule_id"] == "spam_ad"
    assert (data["items"][0]["user_id"], data["items"][0]["full_name"]) == (555, "Иван")


def test_dashboard_aggregates(client) -> None:
    data = client.get("/api/dashboard").json()
    kpis = data["kpis"]
    assert kpis["events_total"] == 3
    assert kpis["block_total"] == 1
    assert kpis["chats_enabled"] == 1
    assert kpis["members_seen"] == 1
    assert data["verdicts"] == {"allow": 1, "review": 1, "block": 1}
    assert data["daily"]
    labels = {c["label"] for c in data["categories"]}
    assert "Вербовка / дропперство" in labels
    assert data["categories"][0]["count"] >= data["categories"][-1]["count"]


@pytest.fixture
async def client_with_old_event(seeded, db) -> TestClient:
    """Клиент с событием трёхдневной давности: вне суток, но внутри недели."""
    repos = Repositories.from_connection(db)
    base = int(time.time())
    await repos.events.add(
        CHAT_ID,
        verdict="block",
        score=70,
        findings=[{"rule_id": "caps_lock", "category": "FLOOD", "score": 70}],
        rule_id="caps_lock",
        now=base - 3 * 86400,
    )
    await db.commit()
    return owner_client(seeded["path"])


def test_dashboard_days_window_and_week_categories(client_with_old_event) -> None:
    """KPI и график — за выбранный период, категории — всегда за неделю.

    Старое событие не попадает в суточные KPI, но остаётся в категориях.
    """
    data = client_with_old_event.get("/api/dashboard", params={"days": 1}).json()
    assert data["kpis"]["events_total"] == 3
    assert all(point["total"] <= 3 for point in data["daily"])
    codes = {c["code"] for c in data["categories"]}
    assert "FLOOD" in codes


def test_rules_and_graph(client) -> None:
    rules = client.get("/api/rules", params={"chat_id": CHAT_ID}).json()
    assert rules["chat_id"] == CHAT_ID
    assert rules["filters"][0]["detector"] == "keywords"
    top = {r["rule_id"]: r["hits"] for r in rules["top_rules"]}
    assert top["recruit_phone"] == 1
    assert top["spam_ad"] == 1

    graph = client.get("/api/graph").json()
    assert graph["node_count"] >= 2
    kinds = {n["type"] for n in graph["nodes"]}
    assert {"rule", "category"} <= kinds
    assert all(edge["weight"] >= 1 for edge in graph["edges"])


def test_users_and_punishments(client) -> None:
    users = client.get("/api/users").json()
    assert users["total"] == 1
    user = users["items"][0]
    assert user["username"] == "ivan"
    assert user["telegram_chat_status"] == "administrator"
    assert user["staff_role"] is None
    assert user["warnings_active"] == 1

    puns = client.get("/api/punishments").json()
    assert puns["total"] == 1
    assert puns["items"][0]["kind"] == "mute"
    assert puns["items"][0]["source"] == "auto"


@pytest.fixture
async def paged(seeded, db) -> TestClient:
    """Вторые review-событие, участник и наказание: есть что листать курсором."""
    repos = Repositories.from_connection(db)
    base = int(time.time())
    await repos.seen_users.touch(CHAT_ID, 777, username="petr", full_name="Пётр", now=base - 300)
    await repos.events.add(
        CHAT_ID,
        verdict="review",
        score=50,
        findings=[{"rule_id": "flood", "category": "FLOOD", "score": 50}],
        rule_id="flood",
        now=base - 200,
    )
    await repos.punishments.add(CHAT_ID, 777, "ban", source="manual", now=base - 100)
    await db.commit()
    return owner_client(seeded["path"])


def test_events_cursor_pagination(paged) -> None:
    first = paged.get("/api/events", params={"limit": 2}).json()
    assert len(first["items"]) == 2
    assert first["next_cursor"]

    second = paged.get("/api/events", params={"limit": 2, "after": first["next_cursor"]}).json()
    assert len(second["items"]) == 2
    assert second["next_cursor"] is None

    ids = [item["id"] for item in first["items"] + second["items"]]
    assert len(ids) == 4 and len(set(ids)) == 4


def test_events_garbage_cursor_means_first_page(paged) -> None:
    page = paged.get("/api/events", params={"after": "not-a-cursor"}).json()
    assert len(page["items"]) == 4


def test_quarantine_cursor_keeps_queue_size(paged) -> None:
    first = paged.get("/api/quarantine", params={"limit": 1}).json()
    assert len(first["items"]) == 1
    assert first["open"] == 2  # размер очереди, а не размер страницы
    assert first["next_cursor"]

    second = paged.get("/api/quarantine", params={"limit": 1, "after": first["next_cursor"]}).json()
    assert len(second["items"]) == 1
    assert second["open"] == 2
    assert second["next_cursor"] is None
    assert first["items"][0]["id"] != second["items"][0]["id"]


def test_users_cursor_pagination(paged) -> None:
    first = paged.get("/api/users", params={"limit": 1}).json()
    second = paged.get("/api/users", params={"limit": 1, "after": first["next_cursor"]}).json()
    assert first["items"][0]["user_id"] != second["items"][0]["user_id"]
    assert second["next_cursor"] is None


def test_punishments_cursor_pagination(paged) -> None:
    first = paged.get("/api/punishments", params={"limit": 1}).json()
    second = paged.get(
        "/api/punishments", params={"limit": 1, "after": first["next_cursor"]}
    ).json()
    assert first["items"][0]["id"] != second["items"][0]["id"]
    assert second["next_cursor"] is None


def test_missing_database_returns_503(tmp_path) -> None:
    missing = TestClient(create_app(tmp_path / "absent.db"))
    assert missing.get("/api/health").status_code == 503


def test_static_site_served(client) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Phylax Chat Manager" in response.text

    css = client.get("/assets/css/app.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]

    script = client.get("/assets/js/shield-api.js")
    assert script.status_code == 200
    assert "javascript" in script.headers["content-type"]


def test_demo_playground_is_removed(client) -> None:
    assert client.get("/playground.html").status_code == 404
    assert client.get("/assets/js/playground.js").status_code == 404
    assert client.get("/assets/js/live/playground.js").status_code == 404
    assert client.get("/assets/js/api-bridge.js").status_code == 404


def test_unversioned_site_files_are_revalidated(client) -> None:
    for path in (
        "/dashboard.html",
        "/messages.html",
        "/assets/css/app.css",
        "/assets/js/shield-api.js",
        "/assets/js/live/dashboard.js",
        "/assets/js/live/messages.js",
    ):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-cache"
        cached = client.get(path, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304
        assert cached.headers["cache-control"] == "no-cache"


def test_api_has_priority_over_static(client) -> None:
    assert client.get("/api/health").headers["content-type"].startswith("application/json")
    assert client.get("/missing.html").status_code == 404


def test_api_is_read_only(client) -> None:
    assert client.post("/api/events").status_code == 405
