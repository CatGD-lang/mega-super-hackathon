"""One SQLite file, real TG polling, two VK runners and a real inline HTTP server."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path
from sqlite3 import connect as inspect_sqlite

import httpx
from aiohttp import web
from process_entry import TG_TOKEN, VK_POLL_ORIGIN

from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore
from app.services import portal
from app.texts import ru
from app.vk.transport.capabilities import REQUIRED_EVENTS
from web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE

ROOT = Path(__file__).resolve().parents[2]
TG_CHAT, PEER, CMID = -10012345, 2_000_000_012, 5
ACTOR, AUTHOR, TG_BOT = 18, 15, int(TG_TOKEN.split(":")[0])
GROUPS = (7, 8)
TEXT = {7: "First VK conversation", 8: "Second VK conversation", TG_BOT: "Telegram conversation"}
FEED = "/api/message-feed"
STREAM = "/api/messages/stream"


class Provider:
    """Strict loopback provider, with barriers at capture and at VK confirmation."""

    def __init__(self):
        self.stamp = int(time.time())
        self.capture = asyncio.Event()
        self.stats = asyncio.Event()
        self.confirm_vk = asyncio.Event()
        self.polling = set()
        self.mutations = []
        self.sent = []
        self.errors = []

    @web.middleware
    async def report_errors(self, request, handler):
        try:
            return await handler(request)
        except Exception as exc:
            self.errors.append(f"{request.method} {request.path}: {exc!r}")
            raise

    async def vk_method(self, request):
        method = request.match_info["method"]
        bearer = request.headers["Authorization"]
        group = int(bearer.removeprefix("Bearer e2e-vk-"))
        assert group in GROUPS
        data = dict(await request.post())
        assert data.pop("v") == "5.199"
        if method == "groups.getLongPollSettings":
            assert data == {"group_id": str(group)}
            result = {
                "is_enabled": 1, "api_version": "5.199",
                "events": dict.fromkeys(REQUIRED_EVENTS, 1),
            }
        elif method == "groups.getLongPollServer":
            assert data == {"group_id": str(group)}
            result = {"server": f"{VK_POLL_ORIGIN}/vk/poll/{group}", "key": f"key-{group}", "ts": 1}
        elif method == "messages.getConversationMembers":
            assert data["peer_id"] == str(PEER)
            result = {"count": 2, "items": [
                {"member_id": -group, "is_admin": True},
                {"member_id": AUTHOR, "is_admin": False, "is_owner": False},
            ]}
        elif method == "messages.getConversationsById":
            assert data == {"peer_ids": str(PEER), "group_id": str(group)}
            result = {"count": 1, "items": [{
                "peer": {"type": "chat", "id": PEER},
                "chat_settings": {"state": "in", "acl": {"can_moderate": True}},
            }]}
        elif method == "messages.getByConversationMessageId":
            assert data == {"peer_id": str(PEER), "conversation_message_ids": str(CMID)}
            result = {"count": 1, "items": [self.vk_message(group, AUTHOR)]}
        elif method == "messages.delete":
            assert data == {"peer_id": str(PEER), "cmids": str(CMID), "delete_for_all": "1"}
            self.mutations.append(("vk", group, int(data["peer_id"]), int(data["cmids"])))
            await self.confirm_vk.wait()
            result = [{"peer_id": PEER, "conversation_message_id": CMID, "response": 1}]
        else:
            raise AssertionError(f"unexpected fake VK method {method}")
        return web.json_response({"response": result})

    def vk_message(self, group, author):
        return {
            "peer_id": PEER, "conversation_message_id": CMID, "from_id": author,
            "id": group * 100 + CMID, "date": self.stamp, "text": TEXT[group],
        }

    async def vk_poll(self, request):
        group = int(request.match_info["group"])
        query = request.query
        assert group in GROUPS
        assert query["act"] == "a_check" and query["key"] == f"key-{group}"
        assert "Authorization" not in request.headers
        self.polling.add(group)
        if query["ts"] == "1":
            await self.capture.wait()
            return web.json_response({"ts": 2, "updates": [{
                "type": "message_new", "group_id": group, "event_id": "same-wire-id",
                "object": {"message": self.vk_message(group, AUTHOR)},
            }]})
        assert query["ts"] == "2"
        await asyncio.sleep(0.1)  # Simulate an empty long-poll interval.
        return web.json_response({"ts": 2, "updates": []})

    @staticmethod
    def tg_user(user_id):
        return {"id": user_id, "is_bot": user_id == TG_BOT, "first_name": "Fixture",
                "username": "fixture_bot" if user_id == TG_BOT else f"fixture_{user_id}"}

    def tg_message(self, author, message_id, text):
        return {"from": self.tg_user(author), "chat": {
            "id": TG_CHAT, "type": "supergroup", "title": "TG fixture",
        }, "date": self.stamp, "message_id": message_id, "text": text}

    async def telegram(self, request):
        method = request.match_info["method"]
        data = await request.post()
        if method == "getMe":
            result = self.tg_user(TG_BOT) | dict.fromkeys((
                "supports_guest_queries", "supports_inline_queries", "needs_inline_query_location",
                "can_connect_to_business", "has_main_web_app", "has_topics_enabled",
                "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots",
                "supports_join_request_queries",
            ), False) | {"can_join_groups": True, "can_read_all_group_messages": True}
        elif method == "getUpdates":
            self.polling.add(TG_BOT)
            offset = int(data.get("offset", 0))
            if offset <= 1:
                await self.capture.wait()
                result = [{"update_id": 1, "message": self.tg_message(AUTHOR, CMID, TEXT[TG_BOT])}]
            elif offset == 2:
                await self.stats.wait()
                msg = self.tg_message(ACTOR, CMID + 1, "/stats")
                msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len("/stats")}]
                result = [{"update_id": 2, "message": msg}]
            else:
                assert offset == 3
                await asyncio.sleep(0.1)
                result = []
        elif method == "getChatMember":
            assert int(data["chat_id"]) == TG_CHAT
            user = int(data["user_id"])
            assert user in {AUTHOR, ACTOR, TG_BOT}
            result = {"status": "member", "user": self.tg_user(user)} if user == AUTHOR else {
                "status": "creator", "is_anonymous": False, "user": self.tg_user(user),
            }
        elif method == "sendMessage":
            assert int(data["chat_id"]) == TG_CHAT
            self.sent.append(data["text"])
            result = self.tg_message(TG_BOT, 100 + len(self.sent), data["text"])
        elif method == "deleteMessage":
            assert (int(data["chat_id"]), int(data["message_id"])) == (TG_CHAT, CMID)
            self.mutations.append(("telegram", TG_BOT, TG_CHAT, CMID))
            result = True
        else:
            raise AssertionError(f"unexpected fake Telegram method {method}")
        return web.json_response({"ok": True, "result": result})

    @asynccontextmanager
    async def serve(self):
        app = web.Application(middlewares=[self.report_errors])
        app.router.add_post("/vk/method/{method}", self.vk_method)
        app.router.add_get("/vk/poll/{group}", self.vk_poll)
        app.router.add_post(f"/tg/bot{TG_TOKEN}/{{method}}", self.telegram)
        server = web.AppRunner(app, shutdown_timeout=2, handler_cancellation=True)
        await server.setup()
        try:
            await web.TCPSite(server, "127.0.0.1", 0).start()
            yield f"http://127.0.0.1:{server.addresses[0][1]}"
        finally:
            for gate in (self.capture, self.stats, self.confirm_vk):
                gate.set()
            await server.cleanup()


class Processes:
    def __init__(self, path, provider):
        self.path = path
        self.provider = provider
        self.children = {}

    def start(self, role, name, **data):
        logfile = self.path.parent / f"{name}.log"
        marker = self.path.parent / f"stop-{name}"
        # Do not inherit product config, secrets, proxies, or alternate Python modules.
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
        }} | {"PYTHONPATH": str(ROOT), "PYTHONUTF8": "1", "SHIELD_STORE": "sqlite"}
        with logfile.open("wb") as log:
            child = subprocess.Popen(
                [sys.executable, "-u", str(Path(__file__).with_name("process_entry.py")),
                  role, str(self.path), self.provider, str(marker), json.dumps(data)],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
        self.children[name] = (child, logfile, marker)

    def assert_running(self):
        for name, (child, _, marker) in self.children.items():
            if not marker.exists():
                assert child.poll() is None, f"{name} exited with {child.returncode}"

    async def until(self, probe, label, timeout=15):
        async def wait():
            while True:
                self.assert_running()
                value = probe()
                if value:
                    return value
                await asyncio.sleep(0.05)

        try:
            return await asyncio.wait_for(wait(), timeout)
        except TimeoutError:
            raise AssertionError(f"timed out waiting for {label}") from None

    async def stop(self, name):
        child, _, marker = self.children[name]
        marker.touch()
        try:
            return await asyncio.to_thread(child.wait, 12)
        except subprocess.TimeoutExpired:
            child.kill()
            return await asyncio.to_thread(child.wait, 5)

    async def close(self):
        return await asyncio.gather(*(self.stop(name) for name in self.children))

    def logs(self):
        return "\n".join(f"{name}:\n{path.read_text(encoding='utf-8', errors='replace')}"
                         for name, (_, path, _) in self.children.items())


async def setup_db(path, stamp):
    async with closing_db(path) as db:
        await init_db(db)
        org_vk = (await portal.create_org(db, ACTOR, "VK org", platform="vk"))["id"]
        org_tg = (await portal.create_org(db, ACTOR, "TG org"))["id"]
        await portal.create_role(db, org_tg, ACTOR, "moderator", "Moderator", ["moderate"])
        await db.execute(
            "INSERT INTO portal_members(org_id,platform,telegram_id,role_key,created_at) "
            "VALUES (?,'vk',?,'moderator',?)", (org_tg, ACTOR, stamp),
        )
        await db.commit()
        tokens = [await portal.create_session(db, ACTOR, active_org_id=org, platform=platform)
                  for org, platform in ((org_vk, "vk"), (org_tg, "vk"), (org_tg, "telegram"),
                                        (org_vk, "telegram"))]
        scopes = []
        for group, org in zip(GROUPS, (org_vk, org_tg), strict=True):
            store = await ScopedStore.open(path, bot_id=group)
            try:
                chat = await store.allocate_chat(PEER, "conversation", title=f"VK {group}")
            finally:
                await store.close()
            scopes.append((group, PEER, chat.chat_id, org))
            await db.execute("UPDATE chats SET org_id=?, mode='off' WHERE chat_id=?", (
                org, chat.chat_id,
            ))
            await db.commit()
        await db.execute(
            "INSERT INTO chats(chat_id, title, org_id, mode, created_at, updated_at) "
            "VALUES (?, 'TG fixture', ?, 'off', ?, ?)", (TG_CHAT, org_tg, stamp, stamp),
        )
        await db.execute(
            "INSERT INTO message_feed_groups(platform,chat_id) SELECT platform,chat_id FROM chats",
        )
        # Give /stats a known Telegram history; VK will add two real feed:delete audits.
        await db.executemany(
            "INSERT INTO events(platform,bot_id,chat_id,org_id,message_id,"
            "user_id,verdict,created_at) "
            "VALUES('telegram',?,?,?,?,?,?,?)",
            [(TG_BOT, TG_CHAT, org_tg, i, AUTHOR, verdict, stamp)
             for i, verdict in enumerate(("allow", "review"), 1)],
        )
        await db.commit()
        return scopes, tokens


@asynccontextmanager
async def closing_db(path):
    db = await connect(path)
    try:
        yield db
    finally:
        await db.close()


def rows(path, sql, params=()):
    with closing(inspect_sqlite(path)) as db:
        return db.execute(sql, params).fetchall()


def href(chat):
    return f"{FEED}/chats/{chat}/messages"


async def event_from(lines, kind):
    async def read():
        name, data = None, None
        async for line in lines:
            if line.startswith("event: "):
                name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = json.loads(line.removeprefix("data: "))
            elif not line:
                if name == kind:
                    return data
                name, data = None, None
        raise AssertionError(f"SSE closed before {kind!r}")

    try:
        return await asyncio.wait_for(read(), 10)
    except TimeoutError:
        raise AssertionError(f"SSE did not deliver {kind!r}") from None


async def test_shared_sqlite_processes(tmp_path):
    path = tmp_path / "shared.db"
    provider = Provider()
    scopes, tokens = await setup_db(path, provider.stamp)
    (_, _, chat1, org1), (_, _, chat2, org2) = scopes
    assert chat1 != chat2 and org1 != org2
    async with provider.serve() as origin:
        procs = Processes(path, origin)
        ready = tmp_path / "web-ready"
        try:
            procs.start("web", "web", scopes=scopes, ready=str(ready), self_service_groups=[7])
            panel = await procs.until(
                lambda: ready.read_text(encoding="ascii") if ready.exists() else None, "web bind",
            )
            procs.start("telegram", "telegram", chat=TG_CHAT)
            procs.start("vk", "vk-7", scope=scopes[0], panel=panel, self_service=True)
            procs.start("vk", "vk-8", scope=scopes[1])
            await procs.until(lambda: provider.polling == {*GROUPS, TG_BOT}, "all provider polls")
            await procs.until(lambda: rows(path, "SELECT bot_id, delete_for_all FROM vk_feed_grants") == [(7, 1)],
                              "self-service chat capabilities")
            async with AsyncExitStack() as stack:
                one, two, tg, impostor = [await stack.enter_async_context(httpx.AsyncClient(
                    base_url=panel, cookies={SESSION_COOKIE: token}, timeout=5, trust_env=False,
                )) for token in tokens]
                result = (await one.get("/api/ready")).raise_for_status().json()
                assert result["backend"] == "sqlite" and result["checks"]["database"]["ok"]
                for browser, platform, org, chats in (
                    (one, "vk", org1, {chat1}), (two, "vk", org2, {chat2, TG_CHAT}),
                    (tg, "telegram", org2, {chat2, TG_CHAT}),
                ):
                    me = (await browser.get("/api/auth/me")).raise_for_status().json()
                    assert (me["platform"], me["user_id"], me["active_org_id"]) == (
                        platform, ACTOR, org,
                    )
                    items = (await browser.get(f"{FEED}/chats")).raise_for_status().json()["items"]
                    assert {int(i["chat_id"]) for i in items} == chats
                    expected = ["delete", "kick", "unban", "unmute"] if org == org1 else ["delete"]
                    assert all(i["capabilities"] == {"actions": expected}
                               for i in items if i.get("platform") == "vk")
                await impostor.get("/api/auth/me")  # Receive its own valid CSRF cookie.
                assert (await impostor.get(f"{FEED}/chats")).status_code == 403
                assert (await two.get(STREAM, params={"chat_id": chat1})).status_code == 404

                webhook_stream = await open_feed_stream(stack, one, chat1)
                refresh_stream = await open_feed_stream(stack, two, chat2)
                provider.capture.set()
                item = await event_from(webhook_stream, "entry")
                assert (item["platform"], item["chat_id"], item["message_id"],
                        item["user_id"], item["text"]) == (
                    "vk", str(chat1), CMID, str(AUTHOR), TEXT[7],
                )
                assert await event_from(refresh_stream, "refresh") == {}

                await procs.until(lambda: rows(path, "SELECT COUNT(*) FROM message_feed") == [(3,)],
                                  "three captured originals")
                assert set(rows(path, """
                    SELECT f.platform, c.bot_id, c.native_peer_id, f.chat_id, f.org_id,
                           f.message_id, f.user_id, f.text
                    FROM message_feed f JOIN chats c USING (platform,chat_id)
                """)) == {
                    ("vk", 7, PEER, chat1, org1, CMID, AUTHOR, TEXT[7]),
                    ("vk", 8, PEER, chat2, org2, CMID, AUTHOR, TEXT[8]),
                    ("telegram", None, None, TG_CHAT, org2, CMID, AUTHOR, TEXT[TG_BOT]),
                }
                for browser, chat, identity, foreign, status in (
                    (one, chat1, 7, chat2, 404), (two, chat2, 8, chat1, 404),
                    (tg, TG_CHAT, TG_BOT, chat1, 404), (impostor, None, None, chat1, 403),
                ):
                    assert (await browser.get(href(foreign))).status_code == status
                    if chat is not None:
                        item, = (await browser.get(href(chat))).raise_for_status().json()["items"]
                        assert (item["message_id"], item["user_id"], item["text"]) == (
                            CMID, str(AUTHOR), TEXT[identity],
                        )
                    assert (await enqueue(browser, panel, foreign)).status_code == status
                assert (await enqueue(two, panel, TG_CHAT)).status_code == 403  # VK ≠ TG actor.
                targets = [(one, chat1, 7), (two, chat2, 8), (tg, TG_CHAT, TG_BOT)]
                queued = await asyncio.gather(*(enqueue(b, panel, c) for b, c, _ in targets))
                urls = []
                for response in queued:
                    assert response.status_code == 202, response.text
                    ident = response.json()["id"]
                    assert response.json() == {"id": ident, "status": "queued"}
                    urls.append(f"{FEED}/actions/{ident}")
                assert len(set(urls)) == 3
                vk_calls = [("vk", group, PEER, CMID) for group in GROUPS]
                await procs.until(lambda: all(call in provider.mutations for call in vk_calls),
                                  "both VK delete requests")
                try:
                    checks = await asyncio.gather(one.get(urls[0]), two.get(urls[1]),
                                                  one.get(urls[1]), two.get(urls[0]),
                                                  impostor.get(urls[0]))
                    for response in checks[:2]:
                        assert response.raise_for_status().json()["status"] == "running"
                        assert "effect" not in response.json()
                    assert [r.status_code for r in checks[2:]] == [404, 404, 403]
                finally:
                    provider.confirm_vk.set()

                for (browser, _, identity), url in zip(targets, urls, strict=True):
                    await assert_confirmed(browser, url, vk=identity in GROUPS)
                assert sorted(provider.mutations) == sorted([
                    *vk_calls, ("telegram", TG_BOT, TG_CHAT, CMID),
                ])
                assert set(rows(path, """
                    SELECT platform, bot_id, chat_id, org_id, actor_platform, actor_telegram_id,
                           target_user_id, message_id, action, status, effect, attempts,
                           claim_token, lease_expires_at FROM feed_actions
                """)) == {
                    ("vk", 7, chat1, org1, "vk", ACTOR, AUTHOR, CMID,
                     "delete", "succeeded", "deleted", 1, None, None),
                    ("vk", 8, chat2, org2, "vk", ACTOR, AUTHOR, CMID,
                     "delete", "succeeded", "deleted", 1, None, None),
                    ("telegram", None, TG_CHAT, org2, "telegram", ACTOR, AUTHOR, CMID,
                     "delete", "succeeded", None, 1, None, None),
                }
                assert rows(path, """
                    SELECT platform,bot_id,chat_id,org_id,message_id,user_id
                    FROM events WHERE action='feed:delete' ORDER BY bot_id
                """) == [("vk", 7, chat1, org1, CMID, AUTHOR), ("vk", 8, chat2, org2, CMID, AUTHOR)]

                assert rows(path, """
                    SELECT group_id, peer_id, status FROM vk_inbox ORDER BY group_id
                """) == [(7, PEER, "done"), (8, PEER, "done")]
                async with closing_db(path) as db:
                    await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?", (org2, chat1))
                    await db.commit()
                assert (await one.get(href(chat1))).status_code == 404
                assert (await two.get(href(chat1))).raise_for_status().json()["items"] == []
                assert rows(path, "SELECT org_id FROM vk_feed_grants WHERE bot_id=7 AND chat_id=?", (chat1,)) != [(org1,)]
                for browser in (one, two):
                    assert (await browser.get(urls[0])).status_code == 404
                assert await event_from(webhook_stream, "access-revoked") == {}

                # Disable VK runners independently, with the shared schema and TG/web left up.
                assert await asyncio.gather(*(procs.stop(f"vk-{group}") for group in GROUPS)) == [
                    0, 0,
                ]
                assert rows(path, """
                    SELECT group_id, ts, lease_expires_at FROM vk_poll_cursor ORDER BY group_id
                """) == [(7, "2", None), (8, "2", None)]
                await assert_confirmed(two, urls[1], vk=True)  # Read-only audit survives shutdown.
                assert (await tg.get("/api/ready")).raise_for_status().json()["backend"] == "sqlite"
                provider.stats.set()
                await procs.until(
                    lambda: any("Статистика" in text for text in provider.sent), "TG /stats reply",
                )
                # Check numbers without hard-coding command copy from an unrelated worktree.
                stats, = [text for text in provider.sent if "Статистика" in text]
                for field, value in {"total": 2, "allow": 1, "review": 1, "block": 0}.items():
                    line, = [line for line in ru.STATS.splitlines() if f"{{{field}}}" in line]
                    assert line.format(**{field: value}) in stats
                procs.assert_running()
                assert not provider.errors
        except Exception as exc:
            exc.add_note(f"Fake provider errors: {provider.errors}\n{procs.logs()}")
            raise
        finally:
            codes = await procs.close()
        assert codes == [0, 0, 0, 0], procs.logs()


async def open_feed_stream(stack, browser, chat):
    response = await stack.enter_async_context(browser.stream("GET", STREAM, params={
        "chat_id": chat,
    }, timeout=httpx.Timeout(10, read=None)))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    lines = response.aiter_lines()
    assert await event_from(lines, "ready") == {}
    return lines


async def enqueue(browser, origin, chat):
    return await browser.post(f"{href(chat)}/{CMID}/actions", json={"action": "delete"},
                              headers={"Origin": origin, CSRF_HEADER: browser.cookies[CSRF_COOKIE]})


async def assert_confirmed(browser, url, *, vk):
    async def poll():
        while True:
            action = (await browser.get(url)).raise_for_status().json()
            if action["status"] not in {"queued", "running"}:
                return action
            await asyncio.sleep(0.05)

    result = await asyncio.wait_for(poll(), 10)
    expected = {"id": url.rsplit("/", 1)[-1], "status": "succeeded"}
    assert result == (expected | {"effect": "deleted"} if vk else expected)
