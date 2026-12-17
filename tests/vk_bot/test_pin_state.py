from unittest.mock import AsyncMock

import aiosqlite
import pytest

from app.vk.domain.pin_state import PinState
from app.vk.domain.router import Router
from app.vk.transport.events import ServiceAction

from .test_runner import PEER, ingest, runtime


def hint(action="chat_pin_message", *, cmid=30):
    return ServiceAction(bot_id=7, native_peer_id=PEER, native_author_id=14,
                         occurred_at=100, cmid=cmid, action=action, target_cmid=25)


async def set_org(path, chat, org):
    async with aiosqlite.connect(path) as conn:
        await conn.execute("INSERT OR IGNORE INTO portal_orgs VALUES (?, 17, 'org', 100, 'vk')",
                           (org,))
        await conn.execute("UPDATE chats SET org_id = ? WHERE chat_id = ?", (org, chat.chat_id))
        await conn.commit()


def snapshot(*, peer=PEER, cmid=25, state="in", pin_peer=PEER):
    return {"count": 1, "items": [{"peer": {"type": "chat", "id": peer}, "chat_settings": {
        "state": state, "pinned_message": {"peer_id": pin_peer, "conversation_message_id": cmid},
    }}]}


@pytest.mark.parametrize("response,expected", [
    (snapshot(), 25), (snapshot(peer=PEER + 1), None), (snapshot(cmid=26), None),
    (snapshot(state="left"), None), (snapshot(pin_peer=PEER + 1), None), ({}, None),
])
async def test_pin_hint_is_read_only_and_requires_exact_displayed_pin(tmp_path, response, expected):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await set_org(path, chat, 1)
        pins = PinState(path, workers.store, workers.client, clock=workers.clock)
        moderator = AsyncMock()
        workers.handler = Router(workers.store, None, moderator, None, None, pins=pins)
        workers.client.answer = response
        claim = await ingest(workers, hint(), "pin")
        await workers.handle(claim)
        assert not moderator.handle.called
        pin = await pins.current(chat)
        assert (pin.cmid if pin else None) == expected
        await workers.handle(claim)
        assert workers.client.calls == [("messages.getConversationsById", {"peer_ids": [PEER]})]


@pytest.mark.parametrize("invalidate", ["unpin", "expiry", "rebind", "gap", "fence"])
async def test_observation_invalidates_without_writing_to_vk(tmp_path, invalidate):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await set_org(path, chat, 1)
        pins = PinState(path, workers.store, workers.client, clock=workers.clock)
        workers.client.answer = snapshot()
        claim = await ingest(workers, hint(), "pin")
        if invalidate == "fence":
            call = workers.client.call

            async def expiry(method, params):
                workers.clock.now = claim.expires_at
                return await call(method, params)

            workers.client.call = expiry
        await pins.observe(claim, chat, claim.event)
        assert bool(await pins.current(chat)) == (invalidate != "fence")
        if invalidate == "unpin":
            claim = await ingest(workers, hint("chat_unpin_message", cmid=31), "unpin")
            await pins.observe(claim, chat, claim.event)
        elif invalidate == "expiry":
            workers.clock.now += 60
        elif invalidate == "rebind":
            await set_org(path, chat, 2)
        elif invalidate == "gap":
            async with aiosqlite.connect(path) as conn:
                await conn.execute("UPDATE vk_poll_cursor SET generation = generation + 1")
                await conn.commit()
        assert await pins.current(chat) is None
        assert workers.client.calls == [("messages.getConversationsById", {"peer_ids": [PEER]})]
