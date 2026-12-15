"""HTTP-API ручных действий ленты: скоуп, CSRF, очередь и статус."""

from __future__ import annotations

import hashlib
import time

import pytest

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from app.db.database import connect, init_db  # noqa: E402
from app.db.repositories import Repositories  # noqa: E402
from app.services import portal  # noqa: E402
from app.services.feed_action_status import RUNNING_STALE_SECONDS  # noqa: E402
from app.services.feed_policy import RETENTION_SECONDS  # noqa: E402
from web.app import create_app  # noqa: E402
from web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE  # noqa: E402


async def seed(tmp_path):
    path = tmp_path / "actions.db"
    now = int(time.time())
    db = await connect(path)
    await init_db(db)
    org_a = (await portal.create_org(db, 101))["id"]
    org_b = (await portal.create_org(db, 202))["id"]
    owner = await portal.create_session(db, 101, active_org_id=org_a)
    foreign = await portal.create_session(db, 202, active_org_id=org_b)
    await db.execute(
        "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
        "VALUES (?, 303, 'admin', ?)",
        (org_a, now),
    )
    reader = await portal.create_session(db, 303, active_org_id=org_a)
    await db.executemany(
        "INSERT INTO chats(chat_id, title, org_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(-1001, "Own", org_a, now, now), (-1002, "Foreign", org_b, now, now)],
    )
    await db.execute("INSERT INTO message_feed_groups(chat_id) VALUES (-1001), (-1002)")
    await db.executemany(
        """INSERT INTO message_feed(chat_id, message_id, org_id, user_id, created_at, text)
           VALUES (?, ?, ?, 555, ?, ?)""",
        [
            (-1001, 10, org_a, now, "fresh"),
            (-1001, 11, org_a, now - RETENTION_SECONDS, "expired"),
        ],
    )
    await db.commit()
    return path, db, org_a, org_b, owner, reader, foreign


async def test_default_config_issues_csrf_on_selected_get(tmp_path, monkeypatch):
    """При выключенном SHIELD_CSRF cookie выдаётся только на нужных GET."""
    monkeypatch.delenv("SHIELD_CSRF", raising=False)
    path, db, org_a, _org_b, owner, _reader, _foreign = await seed(tmp_path)
    try:
        app = create_app(path, backend="sqlite", serve_site=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            anon = await client.get("/api/auth/me")
            # Гость получает 200 (демо-обзор), но cookie всё равно выдаётся.
            assert anon.status_code == 200
            assert f"{CSRF_COOKIE}=" in anon.headers.get("set-cookie", "")
            token = client.cookies.get(CSRF_COOKIE)
            assert token

            health = await client.get("/api/health")
            assert f"{CSRF_COOKIE}=" not in health.headers.get("set-cookie", "")

            client.cookies.set(SESSION_COOKIE, owner)
            accepted = await client.post(
                "/api/message-feed/chats/-1001/messages/10/actions",
                json={"action": "pin"},
                headers={CSRF_HEADER: token},
            )
            assert accepted.status_code == 202
    finally:
        await db.close()


async def test_actions_are_scoped_csrf_protected_and_idempotent(tmp_path):
    path, db, org_a, _org_b, owner, reader, foreign = await seed(tmp_path)
    try:
        app = create_app(path, backend="sqlite", serve_site=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            url = "/api/message-feed/chats/-1001/messages/10/actions"
            assert (await client.post(url, json={"action": "mute"})).status_code == 401

            client.cookies.set(SESSION_COOKIE, reader)
            assert (await client.post(url, json={"action": "mute"})).status_code == 403
            me = (await client.get("/api/auth/me")).json()
            assert me["capabilities"]["message_feed_actions"] is False

            client.cookies.set(SESSION_COOKIE, owner)
            # Cookie домена/пути выдаёт сам сервер на выбранном GET; не
            # подмешиваем ручной token, иначе httpx заведёт вторую cookie.
            chats = await client.get("/api/message-feed/chats")
            assert chats.status_code == 200
            token = client.cookies.get(CSRF_COOKIE)
            assert token
            headers = {CSRF_HEADER: token}
            # Без заголовка CSRF-пары POST запрещён.
            assert (await client.post(url, json={"action": "mute"})).status_code == 403
            assert (
                await client.post(url, json={"action": "explode"}, headers=headers)
            ).status_code == 422
            assert (
                await client.post(url, json={"action": "mute", "user_id": 1}, headers=headers)
            ).status_code == 422

            accepted = await client.post(url, json={"action": "mute"}, headers=headers)
            assert accepted.status_code == 202
            payload = accepted.json()
            assert payload["status"] == "queued"
            assert isinstance(payload["id"], str)
            action_id = int(payload["id"])

            # Повторный клик, пока действие не завершено, — явный 409.
            assert (
                await client.post(url, json={"action": "mute"}, headers=headers)
            ).status_code == 409
            # Другое действие по тому же сообщению разрешено.
            assert (
                await client.post(url, json={"action": "pin"}, headers=headers)
            ).status_code == 202

            status = await client.get(f"/api/message-feed/actions/{action_id}")
            assert status.status_code == 200
            assert status.json() == {"id": str(action_id), "status": "queued"}
            assert "no-store" in status.headers["Cache-Control"]

            client.cookies.set(SESSION_COOKIE, foreign)
            assert (
                await client.get(f"/api/message-feed/actions/{action_id}")
            ).status_code == 404
            client.cookies.set(SESSION_COOKIE, owner)
            assert (
                await client.get("/api/message-feed/actions/999999")
            ).status_code == 404

            # Просроченная строка ленты и чужой чат не ставятся в очередь.
            expired = "/api/message-feed/chats/-1001/messages/11/actions"
            assert (
                await client.post(expired, json={"action": "delete"}, headers=headers)
            ).status_code == 404
            assert (
                await client.post(
                    "/api/message-feed/chats/-1002/messages/10/actions",
                    json={"action": "delete"},
                    headers=headers,
                )
            ).status_code == 404

            me = (await client.get("/api/auth/me")).json()
            assert me["capabilities"]["message_feed_actions"] is True

            # Сохранён дайджест сессии, а не сырой токен.
            async with db.execute(
                "SELECT org_id, actor_telegram_id, session_digest, target_user_id, status "
                "FROM feed_actions WHERE id = ?",
                (action_id,),
            ) as cur:
                row = await cur.fetchone()
            assert row["org_id"] == org_a
            assert row["actor_telegram_id"] == 101
            assert row["target_user_id"] == 555
            assert row["status"] == "queued"
            assert row["session_digest"] == hashlib.sha256(owner.encode()).hexdigest()

            # Зависший running показывается как unknown, но в БД остаётся running.
            await db.execute(
                "UPDATE feed_actions SET status = 'running', claimed_at = ? WHERE id = ?",
                (int(time.time()) - RUNNING_STALE_SECONDS - 1, action_id),
            )
            await db.commit()
            stale = await client.get(f"/api/message-feed/actions/{action_id}")
            assert stale.json()["status"] == "unknown"
            async with db.execute(
                "SELECT status FROM feed_actions WHERE id = ?", (action_id,)
            ) as cur:
                assert (await cur.fetchone())["status"] == "running"
    finally:
        await db.close()


async def test_rate_limit_is_per_actor(tmp_path):
    path, db, org_a, _org_b, owner, _reader, _foreign = await seed(tmp_path)
    try:
        now = int(time.time())
        await db.executemany(
            """INSERT INTO feed_actions
                   (chat_id, message_id, org_id, actor_telegram_id, action,
                    status, created_at, updated_at)
               VALUES (-1001, ?, ?, 101, 'pin', 'succeeded', ?, ?)""",
            [(100 + i, org_a, now, now) for i in range(20)],
        )
        await db.commit()
        app = create_app(path, backend="sqlite", serve_site=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            client.cookies.set(SESSION_COOKIE, owner)
            # Серверная cookie (см. комментарий в основном тесте).
            chats = await client.get("/api/message-feed/chats")
            assert chats.status_code == 200
            headers = {CSRF_HEADER: client.cookies.get(CSRF_COOKIE)}
            response = await client.post(
                "/api/message-feed/chats/-1001/messages/10/actions",
                json={"action": "delete"},
                headers=headers,
            )
            assert response.status_code == 429
    finally:
        await db.close()


async def test_release_uses_current_punishment_in_the_message_chat(tmp_path):
    path, db, _org_a, _org_b, owner, reader, foreign = await seed(tmp_path)
    try:
        now = int(time.time())
        repo = Repositories.from_connection(db).punishments
        mute = await repo.add(-1001, 555, "mute", source="manual", until=now + 10800)
        await repo.add(-1001, 555, "ban", source="manual")
        await repo.add(-1001, 555, "ban", source="manual", until=now - 1)
        absent = await repo.add(-1002, 555, "ban", source="manual")
        revoked = await repo.add(-1001, 555, "ban", source="manual")
        await repo.revoke(revoked)
        app = create_app(path, backend="sqlite", serve_site=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            feed = "/api/message-feed/chats/-1001/messages"
            url = feed + "/10/actions"
            client.cookies.set(SESSION_COOKIE, owner)
            response = (await client.get(feed)).raise_for_status().json()
            assert response["items"][0]["punishments"] == {
                "mute": {"id": str(mute), "until": now + 10800},
            }
            assert (await client.get("/api/message-feed/chats")).status_code == 200
            headers = {CSRF_HEADER: client.cookies.get(CSRF_COOKIE)}
            body = {"action": "unmute", "punishment_id": str(mute)}
            for session, status in [(reader, 403), (foreign, 404)]:
                client.cookies.set(SESSION_COOKIE, session)
                assert (await client.post(url, json=body, headers=headers)).status_code == status
            client.cookies.set(SESSION_COOKIE, owner)
            assert (await client.post(url, json=body)).status_code == 403
            missing = await client.post(url, json={"action": "unmute"}, headers=headers)
            assert missing.status_code == 422
            wrong = await client.post(
                url, json={"action": "unban", "punishment_id": str(absent)}, headers=headers,
            )
            assert wrong.status_code == 409
            queued = await client.post(url, json=body, headers=headers)
            assert queued.status_code == 202
            async with db.execute("SELECT punishment_id FROM feed_actions") as cursor:
                assert (await cursor.fetchone())[0] == mute
            await repo.revoke(mute)
            await db.execute("UPDATE feed_actions SET status = 'succeeded'")
            await db.commit()
            action = await client.get(f"/api/message-feed/actions/{queued.json()['id']}")
            assert action.json()["punishments"] == {}
            assert (await client.post(url, json=body, headers=headers)).status_code == 409
    finally:
        await db.close()
