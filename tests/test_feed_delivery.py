import asyncio
import json
import time

import httpx
import pytest

from app.db.database import connect, init_db
from app.services import portal
from app.services.feed_delivery import TOKEN_ENV, TOKEN_HEADER, WEBHOOK_PATH, FeedPublisher
from web import message_feed
from web.app import create_app
from web.security import SESSION_COOKIE


@pytest.mark.parametrize("secret", ["test-secret", ""])
async def test_webhook_and_stream_scope(tmp_path, monkeypatch, secret):
    monkeypatch.setenv(TOKEN_ENV, secret)
    monkeypatch.setattr(message_feed, "_FEED_REFRESH_INTERVAL", 0.05)
    monkeypatch.setattr(message_feed, "_FEED_KEEPALIVE_INTERVAL", 0.2)
    monkeypatch.setenv("SHIELD_CSRF", "1")
    path = tmp_path / "feed.db"
    db = await connect(path)
    try:
        await init_db(db)
        org = (await portal.create_org(db, 101))["id"]
        foreign = (await portal.create_org(db, 202))["id"]
        token = await portal.create_session(db, 101, active_org_id=org)
        other = await portal.create_session(db, 202, active_org_id=foreign)
        now = int(time.time())
        for chat, owner in [(-1001, org), (-1002, org), (-1003, foreign)]:
            await db.execute(
                "INSERT INTO chats(chat_id, org_id, created_at, updated_at) VALUES (?,?,?,?)",
                (chat, owner, now, now),
            )
            await db.execute("INSERT INTO message_feed_groups(chat_id) VALUES (?)", (chat,))
            await db.execute(
                "INSERT INTO message_feed(chat_id, message_id, org_id, created_at, text) "
                "VALUES (?, 10, ?, ?, ?)", (chat, owner, now, str(chat)),
            )
        await db.commit()
        app = create_app(path, backend="sqlite", serve_site=False)
        url = "/api/messages/stream?chat_id=-1001"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            assert (await client.get(url)).status_code == 401
            client.cookies.set(SESSION_COOKIE, other)
            assert (await client.get(url)).status_code == 404
            body = dict(chat_id=-1001, org_id=org, message_id=10, edit_id=0)
            assert (await client.post(WEBHOOK_PATH, json=body)).status_code == 403
            headers = {TOKEN_HEADER: "test-secret"}
            expected = 422 if secret else 403
            result = await client.post(WEBHOOK_PATH, headers=headers, json={})
            assert result.status_code == expected

            # Exercise the ASGI stream without buffering until EOF (httpx ASGITransport does).
            out = asyncio.Queue()
            stop = asyncio.Event()

            async def receive():
                await stop.wait()
                return {"type": "http.disconnect"}

            scope = {
                "type": "http", "method": "GET", "path": "/api/messages/stream",
                "query_string": b"chat_id=-1001", "scheme": "http", "http_version": "1.1",
                "headers": [(b"cookie", f"{SESSION_COOKIE}={token}".encode())],
            }
            task = asyncio.create_task(app(scope, receive, out.put))
            try:
                async with asyncio.timeout(3):
                    assert (await out.get())["status"] == 200
                    assert b"event: ready" in (await out.get())["body"]
                    if secret:
                        payloads = [{**body, "chat_id": -1002}, {**body, "org_id": foreign}, body]
                        for payload in payloads:
                            result = await client.post(WEBHOOK_PATH, headers=headers, json=payload)
                            assert result.status_code == 204
                        data = (await out.get())["body"].split(b"data: ", 1)[1]
                        item = json.loads(data)
                        assert item["chat_id"] == item["text"] == "-1001"
                        assert item["message_id"] == 10
                    else:
                        # An idle database doesn't trigger a head reload.
                        assert b": keep-alive" in (await out.get())["body"]
                        await db.execute(
                            "UPDATE message_feed SET text = 'new' WHERE chat_id = -1001"
                        )
                        await db.commit()
                        assert b"event: refresh" in (await out.get())["body"]
                        client.cookies.set(SESSION_COOKIE, token)
                        page = await client.get("/api/message-feed/chats/-1001/messages")
                        assert page.raise_for_status().json()["items"][0]["text"] == "new"
                    await db.execute(
                        "UPDATE chats SET org_id = ? WHERE chat_id = -1001", (foreign,)
                    )
                    await db.commit()
                    if secret:
                        await client.post(WEBHOOK_PATH, headers=headers, json=body)
                    while b"event: access-revoked" not in (await out.get())["body"]:
                        pass  # A refresh already queued before the transfer may arrive first.
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=3)
    finally:
        await db.close()


async def test_publisher_is_background_and_cancels_on_shutdown(monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def post(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    publisher = FeedPublisher("http://127.0.0.1:8090", "secret")
    monkeypatch.setattr(publisher, "_post", post)
    publisher.publish(-1001, 1, 10, 0)
    assert not started.is_set()
    await asyncio.wait_for(started.wait(), timeout=1)
    await publisher.close()
    assert stopped.is_set()
