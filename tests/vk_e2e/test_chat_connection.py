"""An explicit VK admin command can connect a chat to a mixed-platform org."""

import time
from contextlib import asynccontextmanager

import httpx
import pytest
from vk_bot.test_review_matrix import rows
from vk_bot.test_moderation import BLOCK, Analyzer
from vk_bot.test_runner import (
    PEER,
    Client,
    ingest,
    install_router,
    message,
    runtime,
    send_one,
    wire_message,
)

from app.db.database import connect
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.review import ReviewRecords
from app.services import portal
from app.vk.domain import commands
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.portal import PortalStore
from app.vk.domain.review import Reviews
from app.vk.domain.router import Router
from app.vk.runner import RuntimePolicy
from app.vk.transport.errors import VkFatalApiError
from web.app import create_app

VK_USER = 15
TG_USER = 42
TG_CHAT = -10012345


class ChatClient(Client):
    def __init__(
        self, *, admin=True, owner_id=None, admin_ids=(), state="in", provider_peer=PEER,
        bot_listed=True, lookup_error=False, member_error=False,
    ):
        super().__init__()
        self.admin, self.state, self.provider_peer = admin, state, provider_peer
        self.owner_id, self.admin_ids = owner_id, admin_ids
        self.bot_listed = bot_listed
        self.lookup_error, self.member_error = lookup_error, member_error

    async def call(self, method, params):
        if method == "messages.getConversationMembers":
            self.calls.append((method, params))
            assert params.get("group_id", 7) == 7 and params["peer_id"] == PEER
            if self.member_error:
                raise VkFatalApiError(917)
            actor = {"member_id": VK_USER}
            if self.admin is not None:
                actor.update(is_admin=self.admin, is_owner=False)
            members = [actor]
            if self.bot_listed:
                members.append({"member_id": -7, "is_admin": True})
            return {"count": len(members), "items": members}
        if method == "messages.getConversationsById":
            self.calls.append((method, params))
            assert params["group_id"] == 7 and params["peer_ids"] == [PEER]
            if self.lookup_error:
                raise VkFatalApiError(917)
            return {"count": 1, "items": [{
                "peer": {"type": "chat", "id": self.provider_peer},
                "chat_settings": {"state": self.state, "title": "VK team chat",
                                  "owner_id": self.owner_id, "admin_ids": list(self.admin_ids)},
            }]}
        return await super().call(method, params)


@asynccontextmanager
async def database(path):
    db = await connect(path)
    try:
        yield db
    finally:
        await db.close()


async def provision(path, primary):
    user = TG_USER if primary == "telegram" else VK_USER
    async with database(path) as db:
        org = (await portal.create_org(db, user, "Team org", platform=primary))["id"]
        await db.execute(
            "INSERT INTO portal_accounts(platform,telegram_id,email,password_hash,created_at) "
            "VALUES (?,?, 'test@example.test', 'unused', 1)", (primary, user),
        )
        token = await portal.create_session(db, user, platform=primary, active_org_id=org)
    return org, token


async def link_actor(db):
    await db.execute(
        "INSERT INTO portal_identity_links VALUES ('vk', ?, 'telegram', ?, 1)",
        (VK_USER, TG_USER),
    )


def self_service():
    return RuntimePolicy.from_env({"SHIELD_VK_SELF_SERVICE": "true"})


async def test_vk_jury_connects_without_peer_id_and_keeps_chat_after_restart(tmp_path, monkeypatch):
    policy = self_service()
    assert policy.commands and policy.direct_messages and not policy.peers
    async with runtime(tmp_path, policy=policy) as (path, workers):
        workers.clock.now = int(time.time())
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        workers.client = ChatClient()
        install_router(path, workers)
        org, token = await provision(path, "vk")

        for cmid, text in ((4, "private chat before setup"), (5, "/ping")):
            await workers.handle(await ingest(workers, message(cmid=cmid, text=text), text))
        assert not workers.client.calls
        assert await workers.store.resolve_chat(PEER) is None
        assert not await rows(path, "SELECT id FROM events")
        assert not await rows(path, "SELECT message_id FROM message_feed")

        command = message(text=f"/linkchat {org}", cmid=6, occurred_at=workers.clock.now)
        claim = await ingest(workers, command, "connect-own")
        await workers.handle(claim)
        assert not await workers.inbox.owns_claim(claim)
        chat = await workers.store.resolve_feed_chat(PEER)
        assert chat is not None and (await workers.store.get_chat(chat)).org_id == org
        assert (await workers.store.get_chat(chat)).mode == "review"
        _, sent = await send_one(workers, [{"peer_id": PEER, "message_id": 0, "conversation_message_id": 8}])
        assert "Беседа подключена" in sent["message"]
        now = workers.clock.now

    async with runtime(tmp_path, policy=policy) as (path, workers):
        workers.clock.now = now + 3
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        assert await workers.store.resolve_feed_chat(PEER) == chat
        assert await workers.store.resolve_feed_chat(PEER + 1) is None
        event = message(cmid=9, text="/ping", occurred_at=workers.clock.now)
        await workers.handle(await ingest(workers, event, "ping-after-restart"))
        _, sent = await send_one(workers, [{"peer_id": PEER, "message_id": 0, "conversation_message_id": 10}])
        assert sent["peer_ids"] == [PEER]

        app = create_app(path, serve_site=False, secure_cookies=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            cookies={"portal_sid": token},
        ) as web:
            listing = (await web.get(f"/api/orgs/{org}/chats")).raise_for_status().json()["items"]
            assert [(c["platform"], c["title"]) for c in listing] == [("vk", "VK team chat")]
            tabs = (await web.get("/api/message-feed/chats")).raise_for_status().json()["items"]
            assert len(tabs) == 1 and tabs[0]["capabilities"]["actions"] == []
            feed = await web.get(f"/api/message-feed/chats/{chat.chat_id}/messages")
            assert [item["text"] for item in feed.raise_for_status().json()["items"]] == ["/ping"]

        # Use a synthetic classifier result and a fake VK membership check.
        workers.client = ChatClient(admin=False)
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        records = ModerationRecords(path, clock=workers.clock)
        reviews = Reviews(workers.store, directory, ReviewRecords(path, clock=workers.clock),
                          peers=policy.peers, linked_peers=True)
        workers.handler = Router(
            workers.store, directory, Moderator(
                workers.store, Analyzer(BLOCK), directory=directory, records=records, clock=workers.clock,
            ), PortalStore(path, bot_id=7, clock=workers.clock), reviews.buttons,
            records=records, reviews=reviews,
        )
        flagged = message(cmid=11, text="synthetic review fixture", occurred_at=workers.clock.now)
        await workers.handle(await ingest(workers, flagged, "review-after-restart"))
        assert await rows(path, "SELECT org_id, action FROM events") == [(org, "review")]
        assert set(await rows(path, "SELECT method FROM vk_operations")) == {("messages.send",)}
        _, sent = await send_one(workers, [{"peer_id": PEER, "message_id": 0, "conversation_message_id": 12}])
        assert sent["peer_ids"] == [PEER] and "/case " in sent["message"]


@pytest.mark.parametrize("case", ["not_admin", "not_owner", "wrong_organization"])
async def test_vk_setup_cannot_bypass_roles_or_move_another_orgs_chat(tmp_path, monkeypatch, case):
    async with runtime(tmp_path, policy=self_service()) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        workers.client = ChatClient(admin=case != "not_admin")
        install_router(path, workers)
        org, _ = await provision(path, "telegram" if case == "not_owner" else "vk")
        original_org = None
        if case == "wrong_organization":
            chat = await workers.store.allocate_chat(PEER, "conversation")
            async with database(path) as db:
                original_org = (await portal.create_org(db, TG_USER, "Another org"))["id"]
                await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?", (original_org, chat.chat_id))
                await db.commit()
        await workers.handle(await ingest(workers, message(text=f"/linkchat {org}"), "denied"))
        _, sent = await send_one(workers, 123)
        assert sent["peer_id"] == PEER
        assert "Беседа подключена" not in sent["message"]
        chat = await workers.store.resolve_chat(PEER)
        assert (await workers.store.get_chat(chat)).org_id == original_org
        assert await workers.store.resolve_feed_chat(PEER) is None
        assert not await rows(path, "SELECT message_id FROM message_feed")


@pytest.mark.parametrize(("primary", "role"), [
    ("telegram", {"admin": None, "owner_id": VK_USER}),
    ("telegram", {"admin": None, "admin_ids": (VK_USER,)}),
    ("telegram", {"admin": True, "lookup_error": True}),
    ("telegram", {"admin": None, "owner_id": VK_USER, "state": None}),
    ("vk", {"admin": True}),
])
async def test_vk_joins_existing_org_and_its_feed_without_effects(
    tmp_path, monkeypatch, primary, role,
):
    async with runtime(tmp_path) as (path, workers):
        workers.clock.now = int(time.time())
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        workers.client = ChatClient(**role)
        install_router(path, workers)
        org, token = await provision(path, primary)
        async with database(path) as db:
            if primary == "telegram":
                await link_actor(db)
            await db.execute(
                "INSERT INTO chats(chat_id, title, org_id, created_at, updated_at) "
                "VALUES (?, 'Telegram team chat', ?, 1, 1)", (TG_CHAT, org),
            )
            await db.execute("INSERT INTO message_feed_groups(chat_id) VALUES (?)", (TG_CHAT,))
            await db.commit()
        chat = await workers.store.allocate_chat(PEER, "conversation")
        original = await workers.store.get_chat(chat)
        assert original.org_id is None
        before = message(text="before connection", occurred_at=workers.clock.now)
        await workers.handle(await ingest(workers, before, "before"))
        workers.clock.now += 3

        command = message(text=f"/linkchat {org}", cmid=6, occurred_at=workers.clock.now)
        claim = await ingest(workers, command, "connect")
        await workers.handle(claim)
        assert not await workers.inbox.owns_claim(claim)
        await workers.handle(claim)  # delivered claim cannot be used twice
        method, sent = await send_one(workers, [{
            "peer_id": PEER, "message_id": 0, "conversation_message_id": 8,
        }])
        assert method == "messages.send" and sent["peer_ids"] == [PEER]
        assert "Беседа подключена" in sent["message"]
        reads = ["messages.getConversationsById"]
        if role["admin"] or role.get("state", "in") is None:
            reads.append("messages.getConversationMembers")
        assert [method for method, _ in workers.client.calls] == [*reads, "messages.send"]
        after = await workers.store.get_chat(chat)
        assert after.org_id == org and after.mode == original.mode
        assert await rows(path, "SELECT message_id, user_id FROM message_feed") == [(8, -7)]
        echo, = wire_message(
            "message_reply", from_id=-7, conversation_message_id=8, text=sent["message"],
            date=workers.clock.now, random_id=sent["random_id"], id=0,
        )
        await workers.handle(await ingest(workers, echo.event, echo.delivery_key))
        assert await rows(path, "SELECT message_id, user_id FROM message_feed") == [(8, -7)]
        workers.clock.now += 3
        after_message = message(text="/ping", cmid=7, occurred_at=before.occurred_at)
        await workers.handle(await ingest(workers, after_message, "after"))

        app = create_app(path, serve_site=False, secure_cookies=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            cookies={"portal_sid": token},
        ) as web:
            listings = (await web.get(f"/api/orgs/{org}/chats")).raise_for_status().json()
            assert {(c["platform"], c["title"]) for c in listings["items"]} == {
                ("telegram", "Telegram team chat"),
                ("vk", None if role.get("lookup_error") else "VK team chat"),
            }
            summary = (await web.get("/api/dashboard")).raise_for_status().json()
            assert summary["kpis"]["chats_total"] == 2
            tabs = (await web.get("/api/message-feed/chats")).raise_for_status().json()["items"]
            vk_tab, = [c for c in tabs if c.get("platform") == "vk"]
            assert len(tabs) == 2 and vk_tab["capabilities"]["actions"] == []
            messages = await web.get(f"/api/message-feed/chats/{chat.chat_id}/messages")
            original, = messages.raise_for_status().json()["items"]
            assert original["text"] == "/ping"


@pytest.mark.parametrize("case", ["ok", "wrong_peer", "chat_moved", "no_cmid"])
async def test_vk_reply_capture_requires_confirmed_send_in_original_scope(tmp_path, case):
    async def handler(*_args):
        return ("Bot response",)

    async with runtime(tmp_path, handler=handler) as (path, workers):
        org, _ = await provision(path, "vk")
        chat = await workers.store.allocate_chat(PEER, "conversation")
        async with database(path) as db:
            await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?", (org, chat.chat_id))
            await db.execute("INSERT INTO message_feed_groups(chat_id,platform) VALUES (?,'vk')",
                             (chat.chat_id,))
            await db.commit()
        claim = await ingest(workers, message(text="original"))
        await workers.handle(claim)

        previous = workers.client.call

        async def call(method, params):
            assert method == "messages.send" and params["peer_ids"] == [PEER]
            assert "peer_id" not in params
            if case == "chat_moved":
                async with database(path) as db:
                    other = (await portal.create_org(db, TG_USER))["id"]
                    await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?",
                                     (other, chat.chat_id))
                    await db.commit()
            return await previous(method, params)

        workers.client.call = call
        await send_one(workers, [{
            "peer_id": PEER + (case == "wrong_peer"), "message_id": 0,
            "conversation_message_id": 0 if case == "no_cmid" else 8,
        }])
        result = await rows(path, "SELECT org_id,user_id,reply_to_message_id,reply_to_user_id "
                                  "FROM message_feed WHERE message_id=8")
        assert result == ([(org, -7, 5, VK_USER)] if case == "ok" else [])


@pytest.mark.parametrize("case", [
    "same_number_unlinked", "not_owner", "not_admin", "bot_left", "wrong_peer_snapshot",
    "already_bound", "dm", "outside_allowlist", "owner_id_is_string", "missing_bot_snapshot",
    "both_probes_fail", "bot_out",
])
async def test_vk_does_not_attach_in_the_wrong_scope(tmp_path, monkeypatch, case):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        owner_id = str(VK_USER) if case == "owner_id_is_string" else (
            VK_USER if case in {"bot_left", "wrong_peer_snapshot"} else None
        )
        workers.client = ChatClient(
            admin=case not in {"not_admin", "owner_id_is_string"},
            owner_id=owner_id,
            state={"bot_left": "left", "bot_out": "out"}.get(case, "in"),
            provider_peer=PEER + int(case == "wrong_peer_snapshot"),
            lookup_error=case in {"missing_bot_snapshot", "both_probes_fail"},
            bot_listed=case != "missing_bot_snapshot",
            member_error=case == "both_probes_fail",
        )
        install_router(path, workers)
        org, _ = await provision(path, "telegram")
        chat = await workers.store.allocate_chat(PEER, "conversation")
        prior_org = None
        async with database(path) as db:
            if case == "same_number_unlinked":
                # A Telegram owner with the same numeric ID is not a VK owner.
                await db.execute("UPDATE portal_orgs SET owner_telegram_id=?", (VK_USER,))
                await db.execute("UPDATE portal_members SET telegram_id=?", (VK_USER,))
                await db.execute("UPDATE portal_accounts SET telegram_id=?", (VK_USER,))
            elif case == "not_owner":
                org = (await portal.create_org(db, VK_USER, "Foreign org"))["id"]
                await link_actor(db)
                await db.execute(
                    "INSERT INTO portal_members(org_id,platform,telegram_id,role_key,created_at) "
                    "VALUES (?, 'telegram', ?, 'admin', 1)", (org, TG_USER),
                )
            else:
                await link_actor(db)
            if case == "already_bound":
                prior_org = (await portal.create_org(db, TG_USER, "Original org"))["id"]
                await db.execute("UPDATE chats SET org_id=? WHERE chat_id=?",
                                 (prior_org, chat.chat_id))
            await db.commit()

        peer = {"dm": VK_USER, "outside_allowlist": PEER + 1}.get(case, PEER)
        claim = await ingest(workers, message(native_peer_id=peer, text=f"/linkchat {org}"))
        await workers.handle(claim)
        assert (await workers.store.get_chat(chat)).org_id == prior_org
        assert not await rows(path, "SELECT chat_id FROM message_feed_groups")
        assert not await workers.inbox.owns_claim(claim)
        if case in {"dm", "outside_allowlist"}:
            assert not workers.client.calls
        else:
            _, sent = await send_one(workers, 123)
            if case in {"not_admin", "owner_id_is_string"}:
                expected = "VK не подтвердил, что вы владелец или администратор"
            elif case in {"same_number_unlinked", "not_owner"}:
                expected = "Права в беседе VK подтверждены, но этот VK-профиль"
            elif case in {"bot_left", "bot_out"}:
                expected = "VK API сообщает, что сообщество бота вышло"
                assert "messages.getConversationMembers" not in dict(workers.client.calls)
            elif case == "already_bound":
                expected = "Беседа уже подключена к другой организации"
            elif case == "both_probes_fail":
                expected = "VK запретил боту читать список участников этой беседы (код 917)"
            else:
                expected = "VK API не вернул достаточно данных"
            assert expected in sent["message"]
