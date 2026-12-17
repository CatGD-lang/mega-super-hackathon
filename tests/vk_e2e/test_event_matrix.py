"""Ingress cases where a syntax assertion alone cannot prove routing or side effects."""

import json

import pytest
from vk_bot.test_moderation import BLOCK, Analyzer
from vk_bot.test_review_matrix import rows
from vk_bot.test_runner import (
    PEER,
    ingest,
    install_router,
    message,
    runtime,
    send_one,
    wire_message,
)

from app.db.database import connect
from app.db.repositories import Repositories
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.vk.domain import commands
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.portal import PortalStore
from app.vk.domain.router import Router
from app.vk.transport.events import ClientCapabilities


async def test_C01_start_separates_public_greeting_and_private_portal(tmp_path, monkeypatch):
    caps = ClientCapabilities(True, True, ("callback",))
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        await workers.handle(await ingest(workers, message(text="/start", capabilities=caps)))
        method, public = await send_one(workers, 991)
        assert method == "messages.send" and public["peer_id"] == PEER
        assert public["message"].splitlines() == [
            "Phylax Chat Manager — бот модерации",
            "",
            "Проверяю сообщения, ссылки и пересылки в группе.",
            "",
            "Добавьте меня в группу, назначьте администратором и выберите режим:",
            "• /mode review — сообщать о подозрительных сообщениях",
            "• /mode auto — удалять нарушения и наказывать по настройкам",
            "",
            "💬 Все доступные команды: /help",
        ]
        assert "keyboard" not in public

        workers.clock.now += 3
        await workers.handle(await ingest(workers, message(
            native_peer_id=15, text="/start", capabilities=caps,
        ), "private-start"))
        method, private = await send_one(workers, [{
            "peer_id": 15, "message_id": 992, "conversation_message_id": 6,
        }])
        assert method == "messages.send" and private["peer_ids"] == [15]
        assert private["message"].splitlines() == [
            "Phylax Chat Manager — панель модерации", "", "Ваш VK ID: 15", "Панель: http://127.0.0.1:8090/",
        ]
        buttons = [button["action"] for row in json.loads(private["keyboard"])["buttons"]
                   for button in row]
        assert [button["type"] for button in buttons] == ["callback"] * 3
        assert buttons[-1]["label"] == "Привязать к аккаунту сайта"


@pytest.mark.parametrize("text", ["/unknown", "/mode@other off"])
async def test_gate_and_detection_follow_original_capture(tmp_path, monkeypatch, text):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9,17,'fixture',100,'vk')")
            await conn.execute("UPDATE chats SET org_id=9,mode='review' WHERE chat_id=?",
                               (chat.chat_id,))
            await conn.execute("INSERT INTO message_feed_groups(chat_id,platform) VALUES (?,'vk')",
                               (chat.chat_id,))
            await conn.commit()
        finally:
            await conn.close()

        class CaptureAwareAnalyzer(Analyzer):
            async def analyze(self, context):
                assert await rows(path, "SELECT org_id,text FROM message_feed WHERE message_id=8"
                                        " AND chat_id=?", (chat.chat_id,)) == [(9, context.text)]
                return await super().analyze(context)

        analyzer = CaptureAwareAnalyzer(BLOCK)
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        records = ModerationRecords(path, clock=workers.clock)
        moderator = Moderator(workers.store, analyzer, directory=directory,
                              clock=workers.clock, records=records)
        workers.handler = Router(
            workers.store, directory, moderator, PortalStore(path, bot_id=7, clock=workers.clock),
            ButtonRegistry(bot_id=7), shortname="shield", records=records,
        )
        provider = workers.client.call

        async def call(method, params):
            if method == "messages.getConversationMembers":
                assert params == {"peer_id": PEER, "count": 200, "offset": 0}
                return {"count": 2, "items": [
                    {"member_id": 15, "is_admin": False, "is_owner": False},
                    {"member_id": -7, "is_admin": True},
                ]}
            assert method == "messages.send"
            return await provider(method, params)

        workers.client.call = call

        async def receive(cmid, text, peer=PEER, **fields):
            delivery, = wire_message(peer_id=peer, from_id=15, conversation_message_id=cmid,
                                     text=text, **fields)
            claim = await ingest(workers, delivery.event, delivery.delivery_key)
            await workers.handle(claim)
            assert not await workers.inbox.owns_claim(claim)

        await receive(5, "/mode off")  # Known and denied, not analyzed.
        _, response = await send_one(workers, [{
            "peer_id": PEER, "message_id": 0, "conversation_message_id": 10,
        }])
        assert "нет прав" in response["message"] and response["peer_ids"] == [PEER]
        await receive(6, "/ping")  # Same actor/peer inside command throttle.
        await receive(7, "/unknown", PEER + 1)  # Outside the conversation allowlist.
        assert not analyzer.calls and await workers.operations.claim(7, ttl_seconds=1) is None
        assert (await workers.store.get_chat(chat)).mode == "review"
        assert await workers.store.resolve_chat(PEER + 1) is None
        # Not our command: analyze the original with link targets and forward author hints.
        url = "https://example.test/target"
        await receive(8, text, fwd_messages=[{"from_id": 16, "text": "quoted"}],
                      attachments=[{"type": "link", "link": {"url": url}}])
        context, = analyzer.calls
        assert context.text == text
        assert context.urls == (url,) and context.forwarded == {"vk_author_ids": [16]}
        assert await rows(path, "SELECT org_id,user_id,action FROM events") == [(9, 15, "review")]
        assert await rows(path, "SELECT message_id FROM message_feed ORDER BY message_id") == [
            (5,), (6,), (8,), (10,),
        ]
        assert await rows(path, "SELECT 1 FROM warnings") == []
        assert await workers.operations.claim(7, ttl_seconds=1) is None


@pytest.mark.parametrize("kind", ["message_delete", "channel_post", "business_message"],
                         ids=["E39", "E48-channel", "E48-business"])
def test_unsupported_ingress_cannot_claim_a_delete_or_invent_scope(kind):
    assert wire_message(kind, peer_id=PEER, conversation_message_id=5) == ()


async def test_T17_deadlines_and_cleanup_do_not_change_other_scopes(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        store = workers.store
        chat = await store.allocate_chat(PEER, "conversation")
        user = UserRef("vk", 15)
        conn = await connect(path)
        other = await ScopedStore.open(path, bot_id=8)
        try:
            other_chat = await other.allocate_chat(PEER, "conversation")
            tg = Repositories.from_connection(conn, platform="telegram")
            tg_chat = (await tg.chats.get_or_create(-100)).chat_id
            for scope, ref in ((store, chat), (other, other_chat)):
                await scope.add_warning(ref, user, now=100, ttl_seconds=20)
                await scope.grant_immunity(ref, user, until=120, now=100)
                assert await scope.count_warnings(ref, user, now=119) == 1
                assert await scope.count_warnings(ref, user, now=120) == 0
                assert await scope.immunity_until(ref, user, now=119) == 120
                assert await scope.immunity_until(ref, user, now=120) is None
            await tg.warnings.add(tg_chat, user.user_id, now=100, ttl_seconds=20)
            await tg.immunities.grant(tg_chat, user.user_id, until=120, now=100)

            await store.grant_immunity(chat, UserRef("vk", 16), until=130, now=120)
            immunities = await rows(path, 'SELECT platform,chat_id,user_id,"until" FROM immunities')
            assert set(immunities) == {
                ("vk", chat.chat_id, 16, 130),
                ("vk", other_chat.chat_id, 15, 120),
                ("telegram", tg_chat, 15, 120),
            }
            assert await tg.warnings.purge_expired(now=120) == 1
            assert set(await rows(path, "SELECT platform,chat_id,expires_at FROM warnings")) == {
                ("vk", chat.chat_id, 120), ("vk", other_chat.chat_id, 120),
            }
        finally:
            await other.close()
            await conn.close()
