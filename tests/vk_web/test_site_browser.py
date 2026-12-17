"""Run with Playwright and its Chromium, or set SHIELD_TEST_CHROMIUM to a local binary."""

import asyncio
import json
import os
import socket
import time

import pytest
import uvicorn

from app.db.database import connect, init_db
from app.services import portal, portal_identity
from web import message_feed
from web.app import create_app

USER = 123456789
AUTHOR = 17
CHAT = -2**52
BOT = 7
CODE = "00AB1357"
PASSWORD = "BrowserFixture12!"
TEXT = '<img src=x onerror=alert(1)> https://example.invalid/path <b>literal</b>'
ORIGINAL = 31
ALL_ACTIONS = {"mute", "unmute", "ban", "unban", "kick", "pin", "delete", "unpin"}


@pytest.fixture
async def chromium():
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as driver:
        path = os.getenv("SHIELD_TEST_CHROMIUM")
        if not path and not os.path.isfile(driver.chromium.executable_path):
            pytest.skip("install Playwright Chromium or set SHIELD_TEST_CHROMIUM")
        browser = await driver.chromium.launch(executable_path=path)
        try:
            yield browser
        finally:
            await browser.close()


@pytest.fixture
async def site(tmp_path, monkeypatch):
    monkeypatch.setattr(message_feed, "load_local_config", lambda: None)
    path = tmp_path / "browser.sqlite"
    db = await connect(path)
    now = int(time.time())
    try:
        await init_db(db)
        vk = (await portal.create_org(db, USER, "VK test org", platform="vk"))["id"]
        tg = (await portal.create_org(db, USER, "Telegram test org"))["id"]
        await db.execute(
            "INSERT INTO portal_members(org_id,platform,telegram_id,role_key,created_at) "
            "VALUES (?,'telegram',?,'analyst',?)", (vk, USER, now),
        )
        await db.execute(
            "INSERT INTO portal_codes(code,org_id,platform,kind,role_key,telegram_id,"
            "created_at,expires_at) VALUES (?,?,'vk','connect','owner',?,?,?)",
            (CODE, vk, USER, now, now + 600),
        )
        invite = await portal.create_invite_code(db, tg, USER, "viewer")
        tg_invite = await portal.create_invite_code(db, tg, USER, "viewer")
        await db.execute(
            "INSERT INTO chats(platform,chat_id,title,org_id,bot_id,native_peer_id,peer_kind,"
            "enabled,created_at,updated_at) VALUES ('vk',?,'VK fixture chat',?,7,2000000001,"
            "'conversation',1,?,?)", (CHAT, vk, now, now),
        )
        await db.execute(
            "INSERT INTO message_feed_groups(platform,chat_id) VALUES ('vk',?)", (CHAT,),
        )
        await db.executemany(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,"
            "text,media,media_type) VALUES ('vk',?,?,?,?,?,?,?, 'image/png')",
            [(CHAT, ORIGINAL, vk, now, AUTHOR, TEXT, b"abcdef"),
             (CHAT, ORIGINAL + 1, vk, now, AUTHOR + 1, "Another original", None)],
        )
        await db.execute(
            "INSERT INTO message_feed_edits(platform,chat_id,message_id,org_id,created_at,"
            "user_id,text,revision_key) VALUES('vk',?,?,?,?,?,'Observed revision','demo')",
            (CHAT, ORIGINAL, vk, now, AUTHOR),
        )
        await db.execute(
            "UPDATE message_feed SET reply_to_message_id=?,reply_to_user_id=? "
            "WHERE platform='vk' AND chat_id=? AND message_id=?",
            (30, AUTHOR + 1, CHAT, ORIGINAL),
        )
        await db.executemany(
            "INSERT INTO events(platform,chat_id,org_id,bot_id,message_id,user_id,"
            "verdict,action,created_at) VALUES ('vk',?,?,7,?,?,'review','review',?)",
            [(CHAT, vk, ORIGINAL, AUTHOR, now), (CHAT, vk, 37, AUTHOR, now)],
        )
        await db.commit()
        monkeypatch.setenv("SHIELD_VK_GROUP_ID", str(BOT))
        monkeypatch.setenv("SHIELD_VK_FEED_WEBHOOK_SECRET", "local-publisher-fixture")
        monkeypatch.setattr(message_feed, "_FEED_REFRESH_INTERVAL", .10)
        monkeypatch.setattr(message_feed, "_FEED_KEEPALIVE_INTERVAL", .25)
        app = create_app(path, secure_cookies=False, vk_feed_grants={(BOT, CHAT, vk): ALL_ACTIONS})
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(128)
            host, port = listener.getsockname()
            server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if task.done():
                            task.result()
                            raise AssertionError("browser test HTTP server exited")
                        await asyncio.sleep(.01)
                yield f"http://{host}:{port}", db, vk, tg, now, invite["code"], tg_invite["code"]
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 10)
    finally:
        await db.close()


async def submit(page, form, endpoint):
    def matches(response):
        return response.url.endswith(endpoint) and response.request.method == "POST"

    async with page.expect_response(matches) as got:
        await page.locator(f"#{form} button[type=submit]").click()
    return await got.value


async def register_vk(page, base, *, invite=None):
    await page.goto(base + "/portal.html")
    await page.locator('[data-auth-tab="register"]').click()
    await page.select_option("#reg-platform", "vk")
    await page.fill("#reg-id", str(USER))
    await page.fill("#reg-email", "vk-browser@example.invalid")
    await page.fill("#reg-password", PASSWORD)
    assert await page.locator("#reg-code").evaluate("node => node.required")
    assert await page.locator("#reg-code-kind").is_hidden()
    if invite:
        await page.fill("#reg-code", invite)
        denied = await submit(page, "register-form", "/api/auth/register")
        assert denied.status == 400
        assert not (await (await page.request.get("/api/auth/me")).json())["authenticated"]
    await page.fill("#reg-code", CODE)
    response = await submit(page, "register-form", "/api/auth/register")
    assert response.status == 200 and response.request.post_data_json["code"] == CODE
    await page.locator("#account-view").wait_for()


async def test_browser_lists_vk_and_telegram_chats_together(chromium, site):
    base, db, vk, _, now, _, _ = site
    await db.executemany(
        "INSERT INTO chats(chat_id,title,org_id,created_at,updated_at) VALUES (?,?,?,?,?)",
        [(-101, "Telegram first", vk, now, now), (-102, "Telegram second", vk, now, now)],
    )
    await db.executemany("INSERT INTO message_feed_groups(chat_id) VALUES (?)", [(-101,), (-102,)])
    await db.commit()
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        assert await page.locator("#org-vk-command").inner_text() == f"/linkchat {vk}"
        chats = page.locator("#org-chat-list li")
        await chats.get_by_text("VK fixture chat · VK", exact=True).wait_for()
        assert set(await chats.all_text_contents()) == {
            "Telegram first · Telegram", "Telegram second · Telegram", "VK fixture chat · VK",
        }
        assert await page.locator("#kpi-chats").inner_text() == "3"

        await page.goto("/integrations.html")
        vk_row = page.get_by_role("row", name="VK fixture chat", exact=False)
        await vk_row.get_by_text(str(CHAT), exact=True).wait_for()
        await page.get_by_role("row", name="Telegram first", exact=False).wait_for()
        await page.get_by_role("row", name="Telegram second", exact=False).wait_for()

        await page.goto("/dashboard.html")
        await page.get_by_role("cell", name="VK fixture chat · VK", exact=True).wait_for()
        await page.get_by_role("cell", name="Telegram first · Telegram", exact=True).wait_for()

        await page.goto("/messages.html")
        for label in (
            "Telegram first · Telegram", "Telegram second · Telegram", "VK fixture chat · VK",
        ):
            await page.get_by_role("tab", name=label, exact=True).wait_for()
    finally:
        await context.close()


async def test_browser_adds_telegram_login_to_existing_vk_account(chromium, site):
    base, db, vk, _, _, _, _ = site
    target = 187
    path = (await db.execute_fetchall("PRAGMA database_list"))[0][2]
    code = await portal_identity.issue_telegram(path, target)
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        await page.locator("#link-identity").wait_for()
        assert "Telegram ID" in await page.locator("#link-id-label").inner_text()
        assert code
        await page.fill("#link-id", str(target))
        await page.fill("#link-code", code)
        await page.fill("#link-password", PASSWORD)
        response = await submit(page, "link-identity", "/api/auth/link-identity")
        assert response.status == 200
        await page.locator("#link-identity").wait_for(state="hidden")
        assert str(target) in await page.locator("[data-identity=telegram]").inner_text()
        assert await page.input_value("#link-code") == ""
        await page.click("#logout")
        await page.locator("#login-form").wait_for()
        await page.fill("#login", str(target))
        await page.fill("#login-password", PASSWORD)
        logged_in = await submit(page, "login-form", "/api/auth/login")
        assert logged_in.status == 200
        data = await logged_in.json()
        assert (data["platform"], data["user_id"], data["active_org_id"]) == ("vk", USER, vk)
    finally:
        await context.close()


async def test_browser_identity_invite_switch_and_logout(chromium, site):
    base, _, vk, tg, _, invite, tg_invite = site
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        redeems = []

        def watch_redeem(req):
            if req.url.endswith("/auth/redeem"):
                redeems.append(req)

        page.on("request", watch_redeem)
        await register_vk(page, base, invite=invite)
        assert not redeems
        assert await page.locator("#account-platform").inner_text() == "VK"
        await page.fill("#redeem-code", invite)
        assert (await submit(page, "redeem", "/api/auth/redeem")).status == 200
        await page.locator("#org-list button", has_text="VK test org").click()
        await page.locator("#org-name", has_text="VK test org").wait_for()
        feed = await context.new_page()
        await feed.goto("/messages.html")
        await feed.get_by_text(TEXT, exact=True).wait_for()
        delayed = asyncio.Event()
        release = asyncio.Event()
        settled = asyncio.Event()

        async def hold_old_summary(route):
            delayed.set()
            try:
                await release.wait()
                await route.fulfill(json={"kpis": {"events_total": 987654}})
            finally:
                settled.set()

        await page.route("**/api/dashboard?days=14", hold_old_summary, times=1)
        await page.reload()
        await asyncio.wait_for(delayed.wait(), 5)
        await page.locator("#org-list button", has_text="Telegram test org").click()
        await page.locator("#org-name", has_text="Telegram test org").wait_for()
        release.set()
        await asyncio.wait_for(settled.wait(), 5)
        assert await page.get_by_text("987654", exact=True).count() == 0
        await feed.get_by_text(TEXT, exact=True).wait_for(state="detached")
        await feed.locator('.nav a[href="messages.html"]').wait_for(state="detached")
        assert (await (await feed.request.get("/api/auth/me")).json())["active_org_id"] == tg
        assert (await feed.request.get(f"/api/message-feed/chats/{CHAT}/messages")).status == 403
        await page.locator("#logout").click()
        await page.locator("#login-form").wait_for()
        await feed.wait_for_url("**/portal.html")
        assert not (await (await page.request.get("/api/auth/me")).json())["authenticated"]

        await page.locator('[data-auth-tab="register"]').click()
        await page.select_option("#reg-platform", "telegram")
        await page.fill("#reg-id", str(USER))
        await page.fill("#reg-email", "tg-browser@example.invalid")
        await page.fill("#reg-password", PASSWORD)
        await page.select_option("#reg-code-kind", "invite")
        await page.fill("#reg-code", tg_invite)
        async with page.expect_response(lambda r: r.url.endswith("/auth/redeem")) as tg_redeem:
            registration = await submit(page, "register-form", "/api/auth/register")
        assert registration.status == 200 and "code" not in registration.request.post_data_json
        assert (await tg_redeem.value).status == 200
        await page.locator("#account-platform", has_text="Telegram").wait_for()
        await page.locator("#logout").click()
        await page.locator("#login-form").wait_for()
        await page.locator('[data-auth-tab="register"]').click()
        await page.fill("#reg-id", str(USER + 1))
        await page.fill("#reg-email", "tg-no-org@example.invalid")
        await page.fill("#reg-password", PASSWORD)
        assert not await page.locator("#reg-code").evaluate("node => node.required")
        assert (await submit(page, "register-form", "/api/auth/register")).status == 200
        await page.locator("#org-empty").wait_for()
        assert await page.locator("#org-panel").is_hidden()
        assert len(redeems) == 2
        await page.locator("#logout").click()
        await page.locator("#login-form").wait_for()
        for login, platform in ((str(USER), "Telegram"), ("VK-BROWSER@example.invalid", "VK"),
                                (f"vk:{USER}", "VK")):
            await page.fill("#login", login)
            await page.fill("#login-password", PASSWORD)
            assert (await submit(page, "login-form", "/api/auth/login")).status == 200
            await page.locator("#account-platform", has_text=platform).wait_for()
            await page.locator("#logout").click()
            await page.locator("#login-form").wait_for()
        assert vk != tg
    finally:
        await context.close()


async def test_browser_exact_original_plain_text_media_and_action_results(chromium, site):
    base, db, vk, _, now, *_ = site
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        await page.goto("/quarantine.html")
        link = page.get_by_role("link", name="Открыть оригинал в ленте", exact=True)
        await link.wait_for()
        assert await link.count() == 1
        assert await page.get_by_role("button", name="Удалить", exact=True).count() == 0
        href = await link.get_attribute("href")
        assert href == (
            f"/messages.html?org_id={vk}&chat_id={CHAT}&message_id={ORIGINAL}&created_at={now}"
        )
        await link.click()
        await page.get_by_text(TEXT, exact=True).wait_for()
        assert await page.locator(".feed-message").count() == 1
        assert await page.locator(".feed-text img, .feed-text b, .feed-text a").count() == 0
        assert "(#30)" in await page.locator(".feed-reply").inner_text()
        assert await page.locator(".feed-reply a").count() == 0
        assert await page.locator(".feed-message [data-action=unpin]").count() == 0
        media = await page.get_by_role("link", name="Открыть вложение").get_attribute("href")
        partial = await page.request.get(media, headers={"Range": "bytes=1-3"})
        assert partial.status == 206 and await partial.body() == b"bcd"
        visible = page.locator(".feed-message .feed-action:visible")
        assert set(await visible.evaluate_all("items => items.map(e => e.dataset.action)")) == {
            "mute", "ban", "kick", "pin", "delete",
        }

        page.on("dialog", lambda dialog: dialog.accept())
        status = page.locator(".feed-action-status")
        for action, effect, expected, success in (
            ("mute", "emulated", "Локальный мут на 1 час", True),
            ("unmute", "emulated", "Локальный мут снят", True),
            ("ban", "emulated", "действует локальная политика бана", True),
            ("unban", "emulated", "участник не добавлен", True),
            ("kick", "native", "Участник исключён", True),
            ("pin", None, "Нет прав на действие", False),
            ("pin", "native", "Сообщение закреплено", True),
            ("delete", "native", "Результат неизвестен", False),
            ("delete", "deleted", "Сообщение удалено", True),
        ):
            if effect == "deleted":
                # Unknown locks the original row: verify success on a different message.
                assert await page.locator("[data-action=delete]").is_disabled()
                await page.goto(href.replace(f"message_id={ORIGINAL}", f"message_id={ORIGINAL+1}"))
                await page.get_by_text("Another original", exact=True).wait_for()
            async with page.expect_response(lambda r: r.request.method == "POST"
                                            and r.url.endswith("/actions")) as queued:
                await page.locator(f"[data-action={action}]").click()
            response = await queued.value
            assert response.status == 202
            data = await response.json()
            assert data["status"] == "queued"
            await status.get_by_text("В очереди — результат не подтверждён").wait_for()
            if action in ("mute", "ban"):
                await db.execute(
                    "INSERT INTO punishments(platform,chat_id,org_id,user_id,kind,source,"
                    "effect,created_at,until) VALUES ('vk',?,?,?,?,'manual','emulated',?,?)",
                    (CHAT, vk, AUTHOR, action, now, now + 3600),
                )
            if action in ("unmute", "unban"):
                punishment = response.request.post_data_json["punishment_id"]
                assert punishment == str(1 if action == "unmute" else 2)
                await db.execute("UPDATE punishments SET revoked_at=? WHERE id=?",
                                 (now, int(punishment)))
            await db.execute(
                "UPDATE feed_actions SET status=?,effect=?,error_code=? WHERE id=?",
                ("succeeded" if effect else "failed", effect,
                 None if effect else "no_rights", int(data["id"])),
            )
            await db.commit()
            await status.get_by_text(expected, exact=False).wait_for()
            assert (await status.locator(".badge-green").count() > 0) == success

        await page.goto(href.replace(f"created_at={now}", f"created_at={now - 1}"))
        await page.get_by_role("heading", name="Оригинал недоступен").wait_for()
        assert await page.locator(".feed-message").count() == 0
        await page.goto("/messages.html")
        await page.get_by_text("Observed revision", exact=True).wait_for()
        assert await page.locator(".feed-message").count() == 3
        assert await page.locator(".feed-message[data-edit-id='0']").count() == 2
        assert await page.locator(".feed-message:not([data-edit-id='0']) .feed-action").count() == 0
    finally:
        await context.close()


async def test_browser_vk_feed_name_without_original_self_link(chromium, site):
    base, db, vk, _, now, *_ = site
    await db.execute("DELETE FROM message_feed_edits WHERE chat_id=?", (CHAT,))
    await db.execute("DELETE FROM message_feed WHERE chat_id=?", (CHAT,))
    await db.commit()
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        await page.goto("/messages.html")
        empty = page.get_by_role("heading", name="Сообщений нет", exact=True)
        await empty.wait_for()

        await db.execute(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,text) "
            "VALUES ('vk',?,?,?,?,?,'VK live message')", (CHAT, ORIGINAL, vk, now, AUTHOR),
        )
        await db.commit()
        await page.get_by_text("Пользователь VK", exact=True).wait_for()
        assert await empty.count() == 0

        await db.execute("INSERT INTO vk_feed_names VALUES (?,?,?,?,?)",
                         (BOT, vk, AUTHOR, "Автор VK", now))
        await db.commit()
        await page.get_by_text("Автор VK", exact=True).wait_for()
        assert await page.get_by_role("link", name="Открыть сообщение в панели", exact=True).count() == 0

        await db.execute(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,text) "
            "VALUES ('vk',?,?,?,?,?,'Bot reply')", (CHAT, ORIGINAL + 1, vk, now, -BOT),
        )
        await db.commit()
        await page.reload()
        await page.get_by_text("VK live message", exact=True).wait_for()
        assert await page.get_by_text("Bot reply", exact=True).count() == 0
    finally:
        await context.close()


async def test_browser_discovered_actions_change_without_page_reload(chromium, site):
    base, db, vk, _, now, *_ = site
    chat_id = CHAT - 3
    await db.execute(
        "INSERT INTO chats(platform,chat_id,title,org_id,bot_id,native_peer_id,peer_kind,created_at,updated_at) "
        "VALUES ('vk',?,'Dynamic VK chat',?,?,2000000002,'conversation',?,?)", (chat_id, vk, BOT, now, now),
    )
    await db.execute("INSERT INTO message_feed_groups(platform,chat_id) VALUES ('vk',?)", (chat_id,))
    await db.execute(
        "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,text) "
        "VALUES ('vk',?,?,?,?,?,'Dynamic VK message')", (chat_id, ORIGINAL, vk, now, AUTHOR),
    )
    await db.commit()
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        await page.goto("/messages.html")
        await page.get_by_role("tab", name="Dynamic VK chat").click()
        await page.get_by_text("Dynamic VK message", exact=True).wait_for()
        assert await page.get_by_role("button", name="Кик", exact=True).count() == 0
        await db.execute(
            "INSERT INTO vk_poll_cursor(group_id,epoch,lease_expires_at,ts,last_live_poll_at) "
            "VALUES (?,1,?,'1',?)", (BOT, now + 90, now),
        )
        await db.execute(
            "INSERT INTO vk_feed_grants(bot_id,chat_id,org_id,epoch,checked_at,admin,delete_for_all,pin) "
            "VALUES (?,?,?,1,?,1,1,1)", (BOT, chat_id, vk, now),
        )
        await db.commit()
        for label in ("Локальный мут 1 ч", "Локальный бан", "Кик", "Закрепить", "Удалить"):
            await page.get_by_role("button", name=label, exact=True).wait_for()
        assert await page.get_by_role("button", name="Открепить", exact=True).count() == 0
        await db.execute("UPDATE vk_poll_cursor SET gap_reason='history_expired'")
        await db.commit()
        await page.get_by_role("button", name="Локальный мут 1 ч", exact=True).wait_for(state="hidden")
        await page.get_by_role("button", name="Локальный бан", exact=True).wait_for(state="hidden")
        assert await page.get_by_role("button", name="Удалить", exact=True).is_visible()
        await db.execute("UPDATE vk_poll_cursor SET lease_expires_at=NULL")
        await db.commit()
        await page.get_by_role("button", name="Удалить", exact=True).wait_for(state="hidden")
    finally:
        await context.close()


async def test_browser_feed_reconnect_pagination_and_revocation(chromium, site):
    base, db, vk, _, now, *_ = site
    await db.executemany(
        "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,text) "
        "VALUES ('vk',?,?,?,?,?,?)",
        [(CHAT, cmid, vk, now, AUTHOR, f"History {cmid}") for cmid in range(100, 207)],
    )
    await db.commit()
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        fill_head = asyncio.Event()
        vanished = asyncio.Event()

        async def disconnect_first_stream(route):
            await fill_head.wait()
            await route.fulfill(
                content_type="text/event-stream", body="retry: 100\nevent: ready\ndata: {}\n\n",
            )
            vanished.set()

        await page.route("**/api/messages/stream?*", disconnect_first_stream, times=1)
        await page.goto("/messages.html")
        await page.get_by_text("History 206", exact=True).wait_for()
        assert await page.locator(".feed-message").count() == 100
        await page.get_by_role("button", name="Показать ещё").click()
        await page.get_by_text(TEXT, exact=True).wait_for()
        assert await page.locator(".feed-message").count() == 110
        fill_head.set()
        await asyncio.wait_for(vanished.wait(), 3)
        # A committed row not signalled to the publisher is discovered on resync.
        await db.execute(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,text) "
            "VALUES ('vk',?,207,?,?,?,'SQLite only')", (CHAT, vk, now, AUTHOR),
        )
        await db.commit()
        await page.get_by_text("SQLite only", exact=True).wait_for()
        await page.locator('[data-message-id="153"]').scroll_into_view_if_needed()
        anchor = page.locator('[data-message-id="153"]')
        position = (await anchor.bounding_box())["y"]
        await db.execute(
            "INSERT INTO message_feed(platform,chat_id,message_id,org_id,created_at,user_id,text) "
            "VALUES ('vk',?,208,?,?,?,'Committed entry')", (CHAT, vk, now, AUTHOR),
        )
        await db.commit()
        response = await page.request.post("/api/internal/messages/events", data={
            "platform": "vk", "bot_id": BOT, "chat_id": CHAT, "org_id": vk,
            "message_id": 208, "edit_id": 0,
        }, headers={"X-Shield-Feed-Token": "local-publisher-fixture"})
        assert response.status == 204
        await page.get_by_text("Committed entry", exact=True).wait_for()
        await page.evaluate(
            "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))",
        )
        assert abs((await anchor.bounding_box())["y"] - position) < 3
        assert await page.locator(".feed-message").count() == 112

        await db.execute("UPDATE chats SET enabled=0 WHERE chat_id=?", (CHAT,))
        await db.commit()
        await page.get_by_role("heading", name="Чатов нет").wait_for()
        assert await page.locator(".feed-message").count() == 0
        assert (await page.request.get(f"/api/message-feed/chats/{CHAT}/messages")).status == 404
    finally:
        await context.close()


async def test_browser_scoped_projections_and_ingress_gap(chromium, site):
    base, db, vk, _, now, *_ = site
    await db.execute(
        "INSERT INTO vk_poll_cursor(group_id,gap_reason) VALUES (?,'server_reset')", (BOT,),
    )
    await db.execute(
        "INSERT INTO seen_users(platform,chat_id,user_id,full_name,first_seen,last_seen) "
        "VALUES ('vk',?,?,'Observed member',?,?)", (CHAT, AUTHOR, now, now),
    )
    await db.execute(
        "INSERT INTO punishments(platform,chat_id,org_id,user_id,kind,source,effect,created_at,"
        "reason) VALUES ('vk',?,?,?,'mute','manual','emulated',?,'private note')",
        (CHAT, vk, AUTHOR, now),
    )
    await db.commit()
    context = await chromium.new_context(base_url=base)
    try:
        page = await context.new_page()
        await register_vk(page, base)
        await page.locator("#member-list").get_by_text(f"VK ID {USER}").wait_for()
        await page.locator("#member-list").get_by_text(f"Telegram ID {USER}").wait_for()
        summary = await page.request.get("/api/dashboard?days=14")
        assert summary.status == 200 and (await summary.json())["vk_ingress_gap"]
        await page.goto("/dashboard.html")
        await page.locator(".chart-card").wait_for(timeout=5000)
        assert "Поток VK получен не полностью" in await page.locator(".chart-card").inner_text()
        day = page.locator('.chart-col[role="button"]')
        await day.click()
        await page.get_by_role("dialog").get_by_text(TEXT, exact=True).wait_for()
        assert await page.get_by_role("dialog").locator(".feed-message").count() == 2
        await page.get_by_role("button", name="Закрыть", exact=True).click()
        await page.goto("/integrations.html")
        await page.get_by_text("База доступна", exact=True).wait_for()
        checked = page.get_by_role("row", name="Проверено сообщений", exact=False)
        assert await checked.get_by_role("cell").last.inner_text() == "2"
        await page.get_by_role("row", name="VK fixture chat", exact=False).get_by_text(
            str(CHAT), exact=True,
        ).wait_for()
        await page.goto("/users.html")
        selector = page.get_by_label("Чат:", exact=True)
        await selector.select_option(str(CHAT))
        await page.get_by_text("Observed member", exact=True).wait_for()
        await page.get_by_role("row", name="Локальное", exact=False).get_by_text(
            "Действует", exact=True,
        ).wait_for()
        assert await page.get_by_text("private note", exact=True).count() == 0

        await db.execute("DELETE FROM events WHERE org_id=?", (vk,))
        await db.commit()
        await page.goto("/dashboard.html")
        await page.get_by_text("Нет сохранённых проверок за период", exact=True).wait_for()
        assert await page.get_by_text("Сообщений за период нет", exact=True).count() == 0
    finally:
        await context.close()


async def test_browser_existing_navigation_roles_and_invite(chromium, site):
    base, _, _, _, _, *_ = site
    async with await chromium.new_context(base_url=base) as context:
        page = await context.new_page()
        assert (await page.goto("/")).status == 200
        await page.wait_for_url("**/portal.html")
        await page.locator("#login-form").wait_for()
        await register_vk(page, base)
        await page.fill("#new-org-name", "Browser creation")
        created = await submit(page, "create-org", "/api/orgs")
        assert created.status == 200
        org_id = (await created.json())["id"]
        await page.locator("#org-list button.is-active", has_text="Browser creation").wait_for()
        await page.locator("#org-empty-state").wait_for()
        assert not await page.locator(".role-row", has_text="Владелец").get_by_role(
            "button", name="Код входа",
        ).count()
        await page.fill("#org-rename-name", "Browser rename")
        endpoint = f"/api/orgs/{org_id}"
        async with page.expect_response(lambda r: r.url.endswith(endpoint)
                                        and r.request.method == "PATCH") as rename:
            await page.locator("#rename-org button[type=submit]").click()
        renamed = await rename.value
        assert renamed.status == 200
        assert (await renamed.json())["name"] == "Browser rename"
        await page.locator("#org-name", has_text="Browser rename").wait_for()
        await page.fill("#role-key", "reader")
        await page.fill("#role-name", "Browser reader")
        await page.locator('#perm-checkboxes input[value="dashboard"]').check()
        assert (await submit(page, "role-create", endpoint + "/roles")).status == 200
        row = page.locator(".role-row", has_text="Browser reader")
        async with page.expect_response(
            lambda r: r.url.endswith(endpoint + "/invite-codes")
        ) as res:
            await row.get_by_role("button", name="Код входа").click()
        response = await res.value
        assert response.status == 200
        code = await response.json()
        assert code["kind"] == "invite" and code["role_key"] == "reader"
        await page.get_by_text(code["code"], exact=False).wait_for()


async def test_browser_journal_filters_and_rules_graph_are_read_only(chromium, site):
    base, db, vk, _, now, *_ = site
    await db.execute(
        "INSERT INTO chat_filters(platform,chat_id,detector) VALUES ('vk',?,'keywords')", (CHAT,),
    )
    category = json.dumps([{"rule_id": "tag_literal", "category": "SPAM"}])
    cursor = await db.execute(
        "INSERT INTO events(platform,chat_id,org_id,bot_id,message_id,user_id,verdict,action,"
        "rule_id,findings_json,created_at) VALUES ('vk',?,?,?,?,?,'block','delete',?,?,?)",
        (CHAT, vk, BOT, 40, AUTHOR, "tag_literal", category, now),
    )
    await db.execute(
        "INSERT INTO incident_texts(platform,event_id,chat_id,text,created_at) "
        "VALUES ('vk',?,?,?,?)",
        (cursor.lastrowid, CHAT, TEXT, now),
    )
    await db.commit()
    async with await chromium.new_context(base_url=base) as context:
        page = await context.new_page()
        await register_vk(page, base)
        initial = asyncio.Event()
        release = asyncio.Event()

        async def hold_initial(route):
            if "verdict=" in route.request.url:
                await route.continue_()
                return
            response = await route.fetch()
            initial.set()
            await release.wait()
            await route.fulfill(response=response)

        await page.route("**/api/events?*", hold_initial)
        await page.goto("/journal.html")
        await asyncio.wait_for(initial.wait(), 5)
        await page.locator("#live-journal-chat").select_option(str(CHAT))
        await page.locator("#live-journal-verdict").select_option("block")
        try:
            await page.get_by_role("button", name="Применить", exact=True).click()
            await page.locator(".journal-table-card tbody").get_by_text(TEXT, exact=True).wait_for()
        finally:
            release.set()
        await page.wait_for_load_state("networkidle")
        assert await page.locator(".journal-table-card tbody tr").count() == 1
        assert await page.locator(".journal-table-card .trunc img").count() == 0
        await page.goto("/rules.html")
        await page.get_by_label("Чат для правил").select_option(str(CHAT))
        await page.get_by_role("heading", name="Проверки в чате").wait_for()
        await page.get_by_text("Только чтение", exact=True).wait_for()
        await page.goto("/graph.html")
        await page.locator(".relation-toolbar select").first.select_option(str(CHAT))
        await page.locator(".relation-node-source").wait_for()
        assert await page.locator(".relation-wires path").count() == 1
