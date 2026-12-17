import asyncio

import aiosqlite
import pytest

from app.db.vk_storage.moderation import ModerationRecords
from app.vk import runner
from app.vk.domain.membership import Directory
from app.vk.domain.rating import ChatRating
from app.vk.domain.router import Router
from app.vk.transport.events import MemberChange

from .test_runner import PEER, ingest, runtime


@pytest.mark.parametrize("mode", [
    "invite", "link", "no-grant", "off", "payload", "absent", "scope-race", "gap",
    "send-rebind", "send-gap", "send-off",
])
async def test_rating_requires_verified_join(tmp_path, monkeypatch, mode):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")

        async def sql(statement, args=()):
            async with aiosqlite.connect(path) as db:
                rows = await db.execute_fetchall(statement, args)
                await db.commit()
                return rows

        await sql("INSERT INTO portal_orgs VALUES (9, 17, 'old', 100, 'vk'), "
                  "(10, 17, 'new', 100, 'vk')")
        await sql("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
        await sql(
            "INSERT INTO rating_settings(platform, chat_id, join_enabled) VALUES ('vk', ?, ?)",
            (chat.chat_id, mode != "off"),
        )
        action = "chat_invite_user_by_link" if mode == "link" else "chat_invite_user"
        stop = asyncio.Event()
        calls = []

        async def call(method, params):
            calls.append(method)
            if method == "messages.getByConversationMessageId":
                if mode == "scope-race":
                    await sql("UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
                return {"count": 1, "items": [{
                    "peer_id": PEER if mode != "payload" else PEER + 1,
                    "conversation_message_id": params["conversation_message_ids"][0], "date": 100,
                    "action": {"type": action, "member_id": 15},
                }]}
            if method == "messages.getConversationMembers":
                return {"count": 1, "items": [{"member_id": 16 if mode == "absent" else 15}]}
            assert method == "messages.send" and params["peer_id"] == PEER
            assert "Первое наблюдаемое подтверждённое вступление" in params["message"]
            stop.set()
            return 25

        workers.client.call = call
        directory = Directory(workers.client, workers.store, clock=workers.clock)

        def reopen():
            return ChatRating(path, bot_id=7, directory=directory, clock=workers.clock,
                              join_stream=lambda ref, _org: ref == chat and mode != "no-grant")

        workers.rating = reopen()
        workers.handler = Router(
            workers.store, directory, None, None, None,
            records=ModerationRecords(path, clock=workers.clock), rating=workers.rating,
        )

        async def join(cmid):
            event = MemberChange(bot_id=7, native_peer_id=PEER, native_author_id=21,
                                 occurred_at=100, cmid=cmid, action=action, member_id=15)
            claim = await ingest(workers, event, f"join-{cmid}")
            if mode == "gap":
                await sql("UPDATE vk_poll_cursor SET gap_reason='history_expired' WHERE group_id=7")
            await workers.handle(claim)
            assert not await workers.inbox.owns_claim(claim)

        await join(8)
        valid = mode not in {"no-grant", "payload", "absent", "scope-race", "gap"}
        assert await sql("SELECT platform, chat_id, user_id FROM rating_first_joins") == (
            [("vk", chat.chat_id, 15)] if valid else []
        )
        assert await sql("SELECT added_by FROM chats WHERE chat_id=?", (chat.chat_id,)) == [(None,)]
        if not valid:
            assert not await sql("SELECT status FROM vk_operations")
            return
        if mode == "off":
            await sql("UPDATE rating_settings SET join_enabled=1 WHERE platform='vk'")
        await join(9)
        assert await sql("SELECT status FROM vk_operations") == (
            [] if mode == "off" else [("queued",)]
        )
        if mode == "off":
            return
        if mode == "send-rebind":
            await sql("UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
        elif mode == "send-gap":
            await sql("UPDATE vk_poll_cursor SET generation=generation+1 WHERE group_id=7")
        elif mode == "send-off":
            await sql("UPDATE rating_settings SET join_enabled=0 WHERE platform='vk'")
        workers.rating = reopen()

        async def end_on_idle(_stop, _delay):
            stop.set()

        monkeypatch.setattr(runner, "_pause", end_on_idle)
        await asyncio.wait_for(workers.send(stop), timeout=2)
        delivered = mode in {"invite", "link"}
        assert calls.count("messages.send") == int(delivered)
        assert await sql("SELECT status, attempts FROM vk_operations") == [
            ("succeeded", 1) if delivered else ("failed", 0),
        ]
