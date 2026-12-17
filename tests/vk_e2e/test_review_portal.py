"""Acceptance from VK inbox and delivered menus to the review/portal SQLite state."""

import json
import time
from dataclasses import replace

import httpx
import pytest
from vk_bot.test_review_matrix import MODERATOR, SUBJECT, inline_options, press, rows, setup_review
from vk_bot.test_runner import PEER, ingest, install_router, message, runtime, send_one

from app.db.database import connect
from app.services import portal_identity
from app.services.review import DEFAULT_REVIEW_TTL
from app.vk.domain import commands
from app.vk.transport.events import ClientCapabilities, Quote
from web.app import create_app

INLINE = ClientCapabilities(True, True, ("callback",))
NOTICE = 21


async def test_vk_link_code_is_delivered_only_to_the_bound_dm(tmp_path, monkeypatch):
    actor = SUBJECT.user_id
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        await workers.handle(await ingest(workers, message(
            native_peer_id=actor, text="/start", capabilities=INLINE,
        ), "identity-start"))
        _, prompt = await send_one(workers, [{
            "peer_id": actor, "message_id": 900, "conversation_message_id": 7,
        }])
        handle = inline_options(prompt["keyboard"])[portal_identity.BUTTON_TEXT]
        click = press(handle, peer=actor, actor=actor, cmid=7, key="identity-link")
        wrong_peer = replace(click, native_peer_id=PEER)
        await workers.handle(await ingest(workers, wrong_peer, "wrong-peer"))
        assert not await rows(path, "SELECT digest FROM portal_identity_codes")
        workers.client.answer = 901
        claim = await ingest(workers, click, "identity-link")
        await workers.handle(claim)
        method, sent = workers.client.calls[-1]
        assert method == "messages.send" and sent["peer_id"] == actor
        code = sent["message"].splitlines()[0].split(": ")[1]
        assert await rows(path, "SELECT platform, user_id, digest FROM portal_identity_codes") == [
            ("vk", actor, portal_identity._digest(code)),
        ]
        assert not await workers.inbox.owns_claim(claim)
        assert all(code not in (payload or "") for (payload,) in await rows(
            path, "SELECT params_json FROM vk_operations",
        ))
        assert not await rows(path, "SELECT code FROM portal_codes")
        await workers.handle(await ingest(workers, replace(click, event_id="replay"), "replay"))
        assert [p for m, p in workers.client.calls if m == "messages.send"] == [prompt, sent]


@pytest.mark.parametrize("invalid", ["forged", "peer", "rebind", "expired"])
async def test_recovered_review_is_fenced_through_delivered_notice(tmp_path, invalid):
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, _, _ = await setup_review(path, workers)
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (2, 19, 'other', 100, 'vk')")
            await conn.commit()
        finally:
            await conn.close()

        provider = workers.client.call

        async def call(method, params):
            if method == "messages.getConversationMembers":
                assert params["peer_id"] == PEER
                return {"count": 3, "items": [
                    {"member_id": MODERATOR, "is_admin": True},
                    {"member_id": SUBJECT.user_id, "is_admin": False, "is_owner": False},
                    {"member_id": -7, "is_admin": True},
                ]}
            return await provider(method, params)

        workers.client.call = call
        request = replace(original, native_author_id=MODERATOR, cmid=20, text=f"/case #{incident}")
        await workers.handle(await ingest(workers, request, "recover"))
        method, prompt = await send_one(workers, [{
            "peer_id": PEER, "message_id": 991, "conversation_message_id": NOTICE,
        }])
        assert method == "messages.send" and prompt["peer_ids"] == [PEER]
        _, card = await send_one(workers, 998)
        assert "keyboard" not in card  # /case also returns a separate summary.
        payload = inline_options(prompt["keyboard"])["Предупредить без удаления"]
        click = press(payload, cmid=NOTICE)
        if invalid == "forged":
            handle = json.loads(payload)["h"]
            forged = ("A" if handle[0] != "A" else "B") + handle[1:]
            rejected = replace(click, payload_json=json.dumps({"h": forged}))
        elif invalid == "peer":
            rejected = replace(click, native_peer_id=PEER + 1)
        else:
            rejected = click
        if invalid == "expired":
            workers.clock.now += DEFAULT_REVIEW_TTL
        if invalid == "rebind":
            conn = await connect(path)
            try:
                await conn.execute("UPDATE chats SET org_id=2 WHERE chat_id=?", (source.chat_id,))
                await conn.commit()
            finally:
                await conn.close()

        await workers.handle(await ingest(workers, rejected, "rejected"))
        assert await rows(path, "SELECT org_id, action FROM events") == [(1, "review")]
        assert await rows(path, "SELECT platform FROM warnings") == []
        assert await workers.operations.claim(7, ttl_seconds=1) is None
        if invalid not in {"rebind", "expired"}:
            await workers.handle(await ingest(workers, click, "valid"))
            _, response = await send_one(workers, 992)
            assert "Предупреждение записано. Сообщение не удалено." in response["message"]
            await workers.handle(await ingest(workers, replace(click, event_id="replay"), "replay"))
            assert await rows(path, "SELECT org_id, action FROM events") == [(1, "manual:warn")]
            assert await rows(path, "SELECT platform, chat_id FROM warnings") == [
                ("vk", source.chat_id),
            ]
            assert await workers.operations.claim(7, ttl_seconds=1) is None
        assert all(method not in {"messages.delete", "messages.removeChatUser"}
                   for method, _ in workers.client.calls)


@pytest.mark.parametrize("use_picker", [False, True], ids=["direct-code", "choose-org"])
async def test_dm_portal_connects_exact_principal_to_inline_web(tmp_path, monkeypatch, use_picker):
    actor = SUBJECT.user_id
    async with runtime(tmp_path) as (path, workers):
        workers.clock.now = time.time()
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        app = create_app(path, serve_site=False, secure_cookies=False)
        transport = httpx.ASGITransport(app=app)

        async def start(cmid):
            workers.clock.now += 3
            await workers.handle(await ingest(workers, message(
                native_peer_id=actor, cmid=cmid, text="/start", capabilities=INLINE,
            ), f"start-{cmid}"))
            _, prompt = await send_one(workers, [{
                "peer_id": actor, "message_id": 900 + cmid, "conversation_message_id": cmid + 1,
            }])
            assert prompt["peer_ids"] == [actor]
            return inline_options(prompt["keyboard"])

        async def choose(options, label, cmid, key):
            click = press(options[label], peer=actor, actor=actor, cmid=cmid, key=key)
            await workers.handle(await ingest(workers, click, key))

        # Same numeric TG principal does not count as one of the DM actor's VK organizations.
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as web:
            password = "Fixture-pass-7924!"
            tg = await web.post("/api/auth/register", json={
                "telegram_id": actor, "email": "tg@example.test", "password": password,
            })
            assert tg.status_code == 200
            assert (await web.get("/api/auth/me")).json()["platform"] == "telegram"
            tg_org = await web.post("/api/orgs", json={"name": "Telegram example"})
            assert tg_org.status_code == 200

            for n in range(1, 3 if use_picker else 2):
                cmid = n * 4
                await choose(await start(cmid), "Создать организацию", cmid + 1, f"create-{n}")
                _, created = await send_one(workers, 930 + cmid)
                assert created["peer_id"] == actor and "Организация создана" in created["message"]
            vk_orgs = await rows(path, "SELECT id FROM portal_orgs WHERE owner_platform='vk' "
                                       "AND owner_telegram_id=? ORDER BY id", (actor,))
            selected, = vk_orgs[-1]
            workers.client.answer = 944
            await choose(await start(14), "Получить код подключения", 15, "code")
            if use_picker:
                assert not await rows(path, "SELECT org_id FROM portal_codes")
                _, picker = await send_one(workers, [{
                    "peer_id": actor, "message_id": 945, "conversation_message_id": 16,
                }])
                assert "Для какой организации" in picker["message"] and "keyboard" not in picker
                assert picker["message"].splitlines()[-1].endswith(f" · {selected}")
                number = message(native_peer_id=actor, cmid=17, text="2")
                await workers.handle(await ingest(workers, number, "bare-number"))
                assert not await rows(path, "SELECT org_id FROM portal_codes")
                workers.client.answer = 946
                selection = replace(number, cmid=18, reply=Quote(-7, "", actor, 16))
                await workers.handle(await ingest(workers, selection, "choose-second-org"))

            (code, org, platform, target), = await rows(
                path, "SELECT code, org_id, platform, telegram_id FROM portal_codes",
            )
            assert (org, platform, target) == (selected, "vk", actor)
            method, dm = workers.client.calls[-1]
            assert method == "messages.send" and dm["peer_id"] == actor and code in dm["message"]
            assert all(code not in (payload or "") for (payload,) in await rows(
                path, "SELECT params_json FROM vk_operations",
            ))
            assert await rows(path, "SELECT message_id FROM message_feed") == []

            form = {"user_id": actor, "platform": "vk", "code": code,
                    "email": "vk@example.test", "password": password}
            wrong = await web.post("/api/auth/register", json={**form, "user_id": actor + 1})
            assert wrong.status_code == 400
            registered = await web.post("/api/auth/register", json=form)
            assert registered.status_code == 200 and registered.json()["platform"] == "vk"
            me = (await web.get("/api/auth/me")).json()
            assert (me["platform"], me["user_id"], me["active_org_id"], me["role_key"]) == (
                "vk", actor, selected, "owner",
            )
            assert {i["id"] for i in (await web.get("/api/orgs")).json()["items"]} == {
                id_ for (id_,) in vk_orgs
            }
            duplicate = await web.post("/api/auth/redeem", json={"code": code})
            assert duplicate.status_code == 400
