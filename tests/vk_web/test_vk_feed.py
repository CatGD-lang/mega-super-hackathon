"""Inline feed with real scoped portal sessions, migrations and worker queue."""

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.db.database import connect, init_db
from app.services import portal
from app.services.feed_delivery import TOKEN_ENV, TOKEN_HEADER, WEBHOOK_PATH
from app.services.feed_policy import RETENTION_SECONDS
from app.vk.domain.feed_actions import ActionResult, FeedActionConsumer
from web import message_feed
from web.feed_actions import RATE_MAX_ACTIONS, feed_actions_router
from web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE

CHAT, OTHER, DM, FOREIGN = (-2**52 - i for i in range(4))
BOT, PEER, AUTHOR, ACTOR = 7, 2_000_000_015, 15, 18
BASE = "/api/message-feed/chats"
MESSAGES = f"{BASE}/{CHAT}/messages"
ACTION = f"{MESSAGES}/5/actions"
ORIGIN = "http://testserver"
HEADERS = {"origin": ORIGIN, CSRF_HEADER: "pair"}


@pytest.fixture
async def store(tmp_path):
    path = tmp_path / "feed.sqlite3"
    db = await connect(path)
    try:
        await init_db(db)
        org = (await portal.create_org(db, ACTOR, platform="vk"))["id"]
        elsewhere = (await portal.create_org(db, ACTOR))["id"]
        owner = await portal.create_session(db, ACTOR, active_org_id=org, platform="vk")
        same_id = await portal.create_session(db, ACTOR, active_org_id=org)
        foreign = await portal.create_session(db, ACTOR, active_org_id=elsewhere)
        now = int(time.time())
        chats = [
            (CHAT, "Primary", org, BOT, PEER, "conversation"),
            (OTHER, "Other bot", org, 8, PEER, "conversation"),
            (DM, "DM", org, BOT, 5, "dm"),
            (FOREIGN, "Foreign", elsewhere, BOT, PEER + 1, "conversation"),
        ]
        await db.executemany(
            """INSERT INTO chats(platform, chat_id, title, org_id, bot_id, native_peer_id,
                                  peer_kind, created_at, updated_at)
               VALUES ('vk', ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(*chat, now, now) for chat in chats],
        )
        await db.execute(
            "INSERT INTO chats(chat_id,title,org_id,created_at,updated_at) VALUES(-100,'TG',?,?,?)",
            (org, now, now),
        )
        await db.execute(
            "INSERT INTO message_feed_groups(platform,chat_id) SELECT platform,chat_id FROM chats",
        )
        await db.executemany(
            """INSERT INTO message_feed(platform, chat_id, message_id, org_id, created_at,
                                        user_id, text, media, media_type, message_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'image/png', 'https://unsafe.example/key')""",
            [
                ("vk", CHAT, 5, org, now, AUTHOR, "vk original", b"abcdef"),
                ("vk", CHAT, 3, org, now, AUTHOR, "wrong event scope", None),
                ("vk", CHAT, 2, org, now - RETENTION_SECONDS, AUTHOR, "expired", b"expired"),
                ("vk", CHAT, 1, elsewhere, now, AUTHOR, "old org", b"old"),
                ("vk", OTHER, 5, org, now, AUTHOR, "another bot", b"bot"),
                ("vk", DM, 5, org, now, AUTHOR, "dm", b"dm"),
                ("vk", FOREIGN, 5, elsewhere, now, AUTHOR, "outside", b"outside"),
                ("telegram", -100, 5, org, now, AUTHOR, "TG original", None),
            ],
        )
        await db.executemany(
            """INSERT INTO message_feed_edits(platform,chat_id,message_id,org_id,created_at,
                                             user_id,text,revision_key,media,media_type)
               VALUES('vk',?,?,?,?,?,?,?,?,'image/png')""",
            [
                (CHAT, 5, org, now, 999, "edit", "first", b"EDIT"),
                (CHAT, 6, org, now, 999, "edit only", "orphan", None),
                (CHAT, 5, elsewhere, now, AUTHOR, "old edit", "old org", b"secret"),
            ],
        )
        await db.executemany(
            """INSERT INTO seen_users(platform,chat_id,user_id,full_name,first_seen,last_seen)
               VALUES (?,?,?,?,?,?)""",
            [("vk", CHAT, AUTHOR, "VK name", now, now),
             ("telegram", -100, AUTHOR, "TG name", now, now)],
        )
        await db.executemany(
            """INSERT INTO events(platform,bot_id,chat_id,org_id,message_id,user_id,
                                  verdict,score,findings_json,created_at)
               VALUES('vk',?,?,?,?,?,'allow',0,'[]',?)""",
            [(BOT, CHAT, org, 5, AUTHOR, now), (BOT, CHAT, elsewhere, 3, AUTHOR, now),
             (8, CHAT, org, 3, AUTHOR, now), (BOT, FOREIGN, elsewhere, 5, AUTHOR, now)],
        )
        await db.commit()
        yield path, db, org, elsewhere, owner, same_id, foreign, now
    finally:
        await db.close()


def app_for(path, *, grants=None):
    app = FastAPI()
    app.include_router(message_feed.message_feed_router(path, vk_grants=grants))
    app.include_router(feed_actions_router(path, vk_grants=grants))
    return app


def browser(app, token):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN,
        cookies={SESSION_COOKIE: token, CSRF_COOKIE: "pair"},
    )


async def test_vk_feed_list_cursor_bucket_and_scoped_media(store):
    path, db, org, elsewhere, owner, same_id, foreign, now = store
    app = app_for(path)
    async with browser(app, same_id) as client:
        assert (await client.get(BASE)).status_code == 403  # TG 18 is not VK owner 18.
    async with browser(app, foreign) as client:
        assert (await client.get(MESSAGES)).status_code == 404
        assert (await client.get(f"{MESSAGES}/5/media")).status_code == 404
    async with browser(app, owner) as client:
        chats = (await client.get(BASE)).raise_for_status().json()["items"]
        assert [x["chat_id"] for x in chats] == [str(OTHER), str(CHAT), "-100"]
        assert all(chat["capabilities"] == {"actions": []} for chat in chats[:2])
        assert chats[1]["platform"] == "vk"
        assert chats[-1] == {"chat_id": "-100", "title": "TG"}
        assert (await client.get(f"{BASE}/{DM}/messages")).status_code == 404
        assert (await client.get(f"{BASE}/{DM}/messages/5/media")).status_code == 404
        bucket = {"bucket_start": now, "bucket_end": now + 1, "limit": 1}
        page = (await client.get(MESSAGES, params=bucket)).raise_for_status().json()
        assert page["total"] == 2
        first, = page["items"]
        assert first["platform"] == "vk" and first["text"] == "edit"
        next_page = (await client.get(MESSAGES, params={
            **bucket, "before": page["next_before"], "before_at": page["next_before_at"],
            "before_edit": page["next_before_edit"],
        })).raise_for_status().json()
        original, = next_page["items"]
        assert original["text"] == "vk original" and original["message_url"] is None
        assert original["full_name"] == "VK name" and original["user_id"] == str(AUTHOR)
        assert next_page["next_before"] is None
        media = await client.get(original["media_url"], headers={"range": "bytes=1-3"})
        assert media.status_code == 206 and media.content == b"bcd"
        assert media.headers["content-range"] == "bytes 1-3/6"
        assert "vk-5.png" in media.headers["content-disposition"]
        assert media.headers["cache-control"] == "private, no-store"
        assert media.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in media.headers["content-security-policy"]
        assert (await client.get(first["media_url"])).content == b"EDIT"
        for suffix in ("5/media?edit_id=3", "2/media", "1/media"):
            assert (await client.get(f"{MESSAGES}/{suffix}")).status_code == 404
        await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?", (elsewhere, CHAT))
        await db.commit()
        assert (await client.get(original["media_url"])).status_code == 404
        assert (await client.get(MESSAGES)).status_code == 404
    async with browser(app, foreign) as client:
        assert (await client.get(f"{MESSAGES}/5/media")).status_code == 404


async def test_quarantine_exact_original_in_existing_feed_route(store):
    path, db, org, elsewhere, owner, same_id, foreign, now = store
    app = app_for(path)
    exact = {"original_id": 5, "original_at": now, "original_org": org}
    async with browser(app, owner) as client:
        data = (await client.get(MESSAGES, params=exact)).raise_for_status().json()
        assert data["next_before"] is None
        original, = data["items"]
        assert original["text"] == "vk original" and original["edit_id"] == 0
        for override in ({"original_id": 6}, {"original_at": now - 1}, {"original_org": elsewhere},
                         {"original_id": 2, "original_at": now - RETENTION_SECONDS}):
            assert (await client.get(MESSAGES, params=exact | override)).status_code == 404
        assert (await client.get(MESSAGES, params=exact | {"before": 5})).status_code == 422
        assert (await client.get(MESSAGES, params={"original_id": 5})).status_code == 422
        assert (await client.get(f"{BASE}/-100/messages", params=exact)).status_code == 404
    async with browser(app, same_id) as client:
        assert (await client.get(MESSAGES, params=exact)).status_code == 403
    async with browser(app, foreign) as client:
        assert (await client.get(MESSAGES, params=exact)).status_code == 404
        await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?", (elsewhere, CHAT))
        await db.commit()
        assert (await client.get(MESSAGES, params=exact)).status_code == 404
        moved = await client.get(MESSAGES, params=exact | {"original_org": elsewhere})
        assert moved.status_code == 404


@asynccontextmanager
async def stream(app, token):
    out = asyncio.Queue()
    stop = asyncio.Event()

    async def receive():
        await stop.wait()
        return {"type": "http.disconnect"}

    task = asyncio.create_task(app({
        "type": "http", "method": "GET", "path": "/api/messages/stream", "scheme": "http",
        "http_version": "1.1", "query_string": f"chat_id={CHAT}".encode(),
        "headers": [(b"cookie", f"{SESSION_COOKIE}={token}".encode())],
    }, receive, out.put))

    async def read():
        return await asyncio.wait_for(out.get(), 2)

    try:
        assert (await read())["status"] == 200
        assert b"event: ready" in (await read())["body"]
        yield read
    finally:
        stop.set()
        await asyncio.wait_for(task, 2)


async def test_vk_publisher_auth_exact_committed_entry_and_stream_resync(store, monkeypatch):
    path, db, org, elsewhere, owner, _, _, _ = store
    monkeypatch.setenv(TOKEN_ENV, "tg-service")
    monkeypatch.setenv("SHIELD_VK_FEED_WEBHOOK_SECRET", "vk-service")
    monkeypatch.setenv("SHIELD_VK_GROUP_ID", str(BOT))
    monkeypatch.setattr(message_feed, "_FEED_REFRESH_INTERVAL", 0.02)
    monkeypatch.setattr(message_feed, "_FEED_KEEPALIVE_INTERVAL", 0.2)
    app = app_for(path)
    event = dict(chat_id=CHAT, org_id=org, message_id=5, edit_id=1, platform="vk", bot_id=BOT)
    async with browser(app, owner) as client, stream(app, owner) as read:
        async def signal(payload, token="vk-service"):
            return await client.post(WEBHOOK_PATH, json=payload, headers={TOKEN_HEADER: token})

        assert (await client.get(f"/api/messages/stream?chat_id={CHAT}", headers={
            "origin": "https://different.example",
        })).status_code == 403
        for payload, token in [(event, "tg-service"), ({**event, "bot_id": 8}, "vk-service"),
                               ({**event, "platform": "telegram"}, "vk-service")]:
            assert (await signal(payload, token)).status_code == 403
        assert (await signal({**event, "text": "not a write API"})).status_code == 422
        assert (await client.post(WEBHOOK_PATH, content=b"x" * 1025, headers={
            TOKEN_HEADER: "vk-service",
        })).status_code == 413
        for patch in ({"org_id": elsewhere}, {"chat_id": OTHER}, {"edit_id": 999},
                      {"edit_id": 0, "message_id": 2}):
            assert (await signal({**event, **patch})).status_code == 204
        assert (await signal(event)).status_code == 204
        while True:
            body = (await read())["body"]
            if b"event: entry" in body:
                break
        assert json.loads(body.split(b"data: ", 1)[1])["text"] == "edit"
        await db.execute("UPDATE message_feed SET text='db-only' WHERE chat_id=?", (CHAT,))
        await db.commit()
        while b"event: refresh" not in (await read())["body"]:
            pass
        async with stream(app, owner):
            history = (await client.get(MESSAGES)).raise_for_status().json()["items"]
            assert any(row["message_id"] == 5 and not row["edited"] and row["text"] == "db-only"
                       for row in history)
        await portal.destroy_session(db, owner, platform="vk")
        while b"event: access-revoked" not in (await read())["body"]:
            pass
        assert (await client.get(f"/api/messages/stream?chat_id={CHAT}")).status_code == 401


async def test_vk_stream_rechecks_moderate_after_role_removal(store, monkeypatch):
    path, db, org, _, _, same_id, _, now = store
    await portal.create_role(
        db, org, ACTOR, "moderator", "Moderator", [portal.PERM_MODERATE], platform="vk",
    )
    await db.execute(
        "INSERT INTO portal_members(org_id,platform,telegram_id,role_key,created_at) "
        "VALUES (?,'telegram',?,'moderator',?)", (org, ACTOR, now),
    )
    await db.commit()
    monkeypatch.setattr(message_feed, "_FEED_REFRESH_INTERVAL", 0.02)
    monkeypatch.setattr(message_feed, "_FEED_KEEPALIVE_INTERVAL", 0.04)
    app = app_for(path, grants={(BOT, CHAT, org): {"pin"}})
    async with browser(app, same_id) as client, stream(app, same_id) as read:
        accepted = await client.post(ACTION, json={"action": "pin"}, headers=HEADERS)
        assert accepted.status_code == 202
        row, = await db.execute_fetchall("SELECT actor_platform FROM feed_actions")
        assert row["actor_platform"] == "telegram"
        await db.execute("UPDATE portal_members SET role_key='admin' WHERE platform='telegram'")
        await db.commit()
        while b"event: access-revoked" not in (await read())["body"]:
            pass
        assert (await client.get(MESSAGES)).status_code == 403
        action_url = f"/api/message-feed/actions/{accepted.json()['id']}"
        assert (await client.get(action_url)).status_code == 403


@pytest.mark.parametrize("group", ["", "0", "invalid", str(2**63)])
async def test_vk_publisher_requires_valid_group(store, monkeypatch, group):
    path, _, org, _, owner, _, _, _ = store
    monkeypatch.setenv(TOKEN_ENV, "tg-service")
    monkeypatch.setenv("SHIELD_VK_FEED_WEBHOOK_SECRET", "vk-service")
    monkeypatch.setenv("SHIELD_VK_GROUP_ID", group)
    async with browser(app_for(path), owner) as client:
        body = dict(chat_id=CHAT, org_id=org, message_id=5, edit_id=0, platform="vk", bot_id=BOT)
        assert (await client.post(WEBHOOK_PATH, json=body, headers={
            TOKEN_HEADER: "vk-service",
        })).status_code == 403


async def test_vk_shared_publisher_secret_does_not_grant_vk_and_rate_is_bounded(store, monkeypatch):
    path, _, org, _, owner, _, _, _ = store
    monkeypatch.setenv(TOKEN_ENV, "same-secret")
    monkeypatch.setenv("SHIELD_VK_FEED_WEBHOOK_SECRET", "same-secret")
    monkeypatch.setenv("SHIELD_VK_GROUP_ID", str(BOT))
    monkeypatch.setattr(message_feed, "_WEBHOOK_MAX_PER_SECOND", 1)
    # Freeze only the feed module's clock, not the event loop's monotonic clock.
    monkeypatch.setattr(message_feed, "time", SimpleNamespace(time=time.time, monotonic=lambda: 0))
    async with browser(app_for(path), owner) as client:
        header = {TOKEN_HEADER: "same-secret"}
        tg_event = dict(chat_id=-100, org_id=org, message_id=5, edit_id=0)
        assert (await client.post(WEBHOOK_PATH, json=tg_event, headers=header)).status_code == 204
        assert (await client.post(WEBHOOK_PATH, json=tg_event, headers=header)).status_code == 429
    async with browser(app_for(path), owner) as client:
        vk_event = {**tg_event, "chat_id": CHAT, "platform": "vk", "bot_id": BOT}
        assert (await client.post(WEBHOOK_PATH, json=vk_event, headers=header)).status_code == 403


async def test_vk_queue_default_closed_and_exact_authorized_worker(store, monkeypatch):
    path, db, org, elsewhere, owner, same_id, foreign, now = store
    monkeypatch.setenv("SHIELD_VK_FEED_WEBHOOK_SECRET", "vk-service")
    monkeypatch.setenv("SHIELD_VK_GROUP_ID", str(BOT))
    delete = {"action": "delete"}
    async with browser(app_for(path), owner) as client:
        assert (await client.post(ACTION, json=delete, headers=HEADERS)).status_code == 403
    assert not await db.execute_fetchall("SELECT id FROM feed_actions")

    grants = {
        (BOT, CHAT, org): {"delete", "unpin", "invalid"},
        (BOT, OTHER, org): {"delete"},  # Wrong bot.
        (8, OTHER, elsewhere): {"pin"},  # Wrong org.
    }
    app = app_for(path, grants=grants)
    async with browser(app, same_id) as client:
        assert (await client.post(ACTION, json=delete, headers=HEADERS)).status_code == 403
    async with browser(app, owner) as client:
        chats = (await client.get(BASE)).raise_for_status().json()["items"]
        assert chats[0]["capabilities"] == {"actions": []}
        assert chats[1]["capabilities"] == {"actions": ["delete"]}
        for headers in ({}, {CSRF_HEADER: "pair"}, {**HEADERS, "origin": "https://outside.example"}):
            assert (await client.post(ACTION, json=delete, headers=headers)).status_code == 403
        rejected = ((CHAT, 6, 404), (CHAT, 2, 404), (OTHER, 5, 403), (DM, 5, 404))
        for chat_id, cmid, expected in rejected:
            url = f"{BASE}/{chat_id}/messages/{cmid}/actions"
            response = await client.post(url, json=delete, headers=HEADERS)
            assert response.status_code == expected
        for action in ("unpin", "mute"):
            response = await client.post(ACTION, json={"action": action}, headers=HEADERS)
            assert response.status_code == 403
        response = await client.post(ACTION, json={**delete, "bot_id": 7}, headers=HEADERS)
        assert response.status_code == 422
        replies = await asyncio.gather(*(
            client.post(ACTION, json=delete, headers=HEADERS) for _ in range(2)
        ))
        assert sorted(reply.status_code for reply in replies) == [202, 409]
        queued = next(reply.json() for reply in replies if reply.status_code == 202)
        assert queued["status"] == "queued"
        url = f"/api/message-feed/actions/{queued['id']}"
        assert (await client.get(url)).json() == queued
        row, = await db.execute_fetchall(
            "SELECT platform,bot_id,org_id,actor_platform,actor_telegram_id,target_user_id,"
            "session_digest FROM feed_actions",
        )
        assert tuple(row) == (
            "vk", BOT, org, "vk", ACTOR, AUTHOR, hashlib.sha256(owner.encode()).hexdigest(),
        )
        actions = []

        async def confirm(task):
            actions.append((task.peer_id, task.message_id, task.target_user_id))
            return ActionResult("succeeded", effect="deleted")

        worker = FeedActionConsumer(
            path, bot_id=BOT, peers=frozenset({PEER}), executors={"delete": confirm},
        )
        assert await worker.run_once()
        assert actions == [(PEER, 5, AUTHOR)]
        assert (await client.get(url)).json() == {
            **queued, "status": "succeeded", "effect": "deleted",
        }
        assert not await worker.run_once()
        for invalid_effect in (None, "private", "native", "emulated"):
            await db.execute("UPDATE feed_actions SET effect=?", (invalid_effect,))
            await db.commit()
            assert (await client.get(url)).json() == {
                **queued, "status": "unknown", "error_code": "unconfirmed",
            }
        await db.execute(
            "UPDATE feed_actions SET status='running', lease_expires_at=?, error_code='private'",
            (now - 1,),
        )
        await db.commit()
        assert (await client.get(url)).json() == {
            **queued, "status": "unknown", "error_code": "unconfirmed",
        }
        await db.execute("UPDATE chats SET bot_id=9 WHERE chat_id=?", (CHAT,))
        await db.commit()
        assert (await client.get(url)).status_code == 404
        await db.execute(
            "UPDATE chats SET bot_id=?, org_id=? WHERE chat_id=?", (BOT, elsewhere, CHAT),
        )
        await db.commit()
        assert (await client.get(url)).status_code == 404
    async with browser(app, foreign) as client:
        assert (await client.get(url)).status_code == 404


async def test_vk_release_and_quota_are_scoped_by_org_and_actor_platform(store):
    path, db, org, elsewhere, owner, _, _, now = store
    await db.executemany(
        """INSERT INTO punishments(platform,chat_id,org_id,user_id,kind,source,created_at,effect)
           VALUES('vk',?,?,?,'mute','manual',?,?)""",
        [(CHAT, org, AUTHOR, now, "emulated"), (CHAT, elsewhere, AUTHOR, now, "emulated"),
         (CHAT, org, AUTHOR, now, "native"), (OTHER, org, AUTHOR, now, "emulated")],
    )
    await db.executemany(
        """INSERT INTO feed_actions (chat_id,message_id,org_id,actor_telegram_id,action,
                                     status,created_at,updated_at)
           VALUES (-100,5,?,?,'delete','failed',?,?)""",
        [(org, ACTOR, now, now)] * RATE_MAX_ACTIONS,
    )
    await db.commit()
    grants = {(BOT, CHAT, org): {"unmute", "delete"}}
    async with browser(app_for(path, grants=grants), owner) as client:
        feed = (await client.get(MESSAGES)).raise_for_status().json()["items"]
        original = next(row for row in feed if row["message_id"] == 5 and not row["edited"])
        assert original["punishments"]["mute"] == {"id": "1", "effect": "emulated", "until": None}
        for forbidden in ("2", "3", "4", str(2**63)):
            body = {"action": "unmute", "punishment_id": forbidden}
            response = await client.post(ACTION, json=body, headers=HEADERS)
            assert response.status_code == 409
        body = {"action": "unmute", "punishment_id": "1"}
        response = await client.post(ACTION, json=body, headers=HEADERS)
        assert response.status_code == 202  # TG principal with same number has exhausted its quota.
        action_url = f"/api/message-feed/actions/{response.json()['id']}"
        assert (await client.post(ACTION, json=body, headers=HEADERS)).status_code == 409
        await db.execute("UPDATE punishments SET revoked_at=? WHERE id=1", (now,))
        await db.execute(
            "UPDATE feed_actions SET status='succeeded', effect='emulated' WHERE platform='vk'",
        )
        await db.commit()
        assert (await client.get(action_url)).json() == {
            "id": response.json()["id"], "status": "succeeded", "effect": "emulated",
            "punishments": {},
        }
        await db.executemany(
            """INSERT INTO feed_actions (platform,bot_id,chat_id,message_id,org_id,actor_platform,
                                         actor_telegram_id,action,status,created_at,updated_at)
               VALUES ('vk',?,?,5,?,'vk',?,'delete','failed',?,?)""",
            [(BOT, CHAT, org, ACTOR, now, now)] * (RATE_MAX_ACTIONS - 1),
        )
        await db.commit()
        response = await client.post(ACTION, json={"action": "delete"}, headers=HEADERS)
        assert response.status_code == 429
