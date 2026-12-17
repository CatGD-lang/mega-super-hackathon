"""Ingress cases where a syntax assertion alone cannot prove routing or side effects."""

import pytest
from vk_bot.test_moderation import BLOCK, Analyzer
from vk_bot.test_review_matrix import rows
from vk_bot.test_runner import PEER, ingest, runtime, send_one, wire_message

from app.db.database import connect
from app.db.vk_storage.moderation import ModerationRecords
from app.vk.domain import commands
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.portal import PortalStore
from app.vk.domain.router import Router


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
        _, response = await send_one(workers, 991)
        assert "нет прав" in response["message"] and response["peer_id"] == PEER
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
            (5,), (6,), (8,),
        ]
        assert await rows(path, "SELECT 1 FROM warnings") == []
        assert await workers.operations.claim(7, ttl_seconds=1) is None


@pytest.mark.parametrize("kind", ["message_delete", "channel_post", "business_message"],
                         ids=["E39", "E48-channel", "E48-business"])
def test_unsupported_ingress_cannot_claim_a_delete_or_invent_scope(kind):
    assert wire_message(kind, peer_id=PEER, conversation_message_id=5) == ()
