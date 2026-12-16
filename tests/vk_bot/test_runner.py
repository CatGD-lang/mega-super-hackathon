from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from app.db.database import connect, init_db
from app.db.vk_storage.ingress import SQLiteInbox
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations, operation_key
from app.db.vk_storage.scoped import ScopedStore
from app.vk.config import ConfigError, VKConfig
from app.vk.domain.delivery import ReplyQueue, neutral_ack, split_text
from app.vk.domain.feed import FeedCapture
from app.vk.runner import RuntimePolicy, Workers, check_schema, run_vk
from app.vk.transport.errors import VkAuthError, VkUnknownOutcome
from app.vk.transport.events import CHAT_BASE, ButtonPress, Delivery, IncomingMessage, Quote
from app.vk.transport.inbox import CommitResult, PollCommit

PEER = CHAT_BASE + 12
TEST_POLICY = RuntimePolicy(frozenset({PEER}), True, True)


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


class Client:
    auth_code = None

    def __init__(self):
        self.calls = []
        self.answer = 1
        self.error = None
        self.stop = None

    async def call(self, method, params):
        self.calls.append((method, params))
        if self.stop is not None:
            self.stop.set()
        if self.error is not None:
            raise self.error
        return self.answer


@asynccontextmanager
async def runtime(tmp_path, *, handler=None, policy=TEST_POLICY):
    path = tmp_path / "bot.db"
    bootstrap = await connect(path)
    try:
        await init_db(bootstrap)
    finally:
        await bootstrap.close()
    store = await ScopedStore.open(path, bot_id=7)
    clock = Clock()
    try:
        yield path, Workers(
            store=store, inbox=SQLiteInbox(path, clock=clock),
            operations=SQLiteOperations(path, clock=clock), replies=ReplyQueue(path, clock=clock),
            feed=FeedCapture(path, bot_id=7, peers=frozenset({PEER}), clock=clock),
            client=Client(), policy=policy, handler=handler, clock=clock,
        )
    finally:
        await store.close()


def message(**fields):
    values = dict(bot_id=7, native_peer_id=PEER, native_author_id=15,
                  occurred_at=100, cmid=5, global_id=192, text="test")
    values.update(fields)
    return IncomingMessage(**values)


async def ingest(workers, event, key="fixture"):
    group = event.bot_id
    lease = await workers.inbox.acquire(group, ttl_seconds=100)
    cursor = (await workers.inbox.poll_state(lease)).cursor
    assert await workers.inbox.commit(lease, PollCommit(
        cursor, "1", (Delivery(key, event.native_peer_id, event),),
    )) is CommitResult.COMMITTED
    await workers.inbox.release(lease)
    return await workers.inbox.claim(group, ttl_seconds=45)


def test_policy_parses_strict_allowlist_without_inheriting_other_platform():
    assert RuntimePolicy.from_env({"SHIELD_FEED_CHAT_IDS": "-10023"}) == RuntimePolicy()
    assert RuntimePolicy.from_env({
        "SHIELD_VK_CONVERSATION_PEERS": f"{PEER}, {PEER}", "SHIELD_VK_DIRECT_MESSAGES": "true",
    }) == RuntimePolicy(frozenset({PEER}), True)
    with pytest.raises(ConfigError, match="CONVERSATION_PEERS"):
        RuntimePolicy.from_env({"SHIELD_VK_CONVERSATION_PEERS": "13"})


async def test_schema_check_never_migrates_or_creates(tmp_path):
    path = tmp_path / "missing.db"
    assert await run_vk(VKConfig(database_path=path), RuntimePolicy(), asyncio.Event()) == 0
    with pytest.raises(ConfigError, match="не найдена"):
        await check_schema(path)
    assert not path.exists()
    conn = await connect(path)
    await conn.close()
    with pytest.raises(ConfigError, match="схему"):
        await check_schema(path)
    async with runtime(tmp_path) as (path, _):
        await check_schema(path)


@pytest.mark.parametrize("answer,error,expected", [
    (42, None, OperationStatus.SUCCEEDED), (True, None, OperationStatus.UNKNOWN),
    (None, VkUnknownOutcome("fixture"), OperationStatus.UNKNOWN),
])
async def test_reply_is_atomically_deduplicated_and_never_blindly_retried(
    tmp_path, answer, error, expected,
):
    async def handler(claim, chat):
        assert chat.native_peer_id == claim.peer_id
        return ("reply",)

    async with runtime(tmp_path, handler=handler) as (_, workers):
        claim = await ingest(workers, message())
        await workers.handle(claim)
        assert not await workers.replies.complete(claim, ("duplicate",))
        assert await workers.inbox.claim(7, ttl_seconds=10) is None
        key = operation_key("inbox-reply", claim.delivery_key, "0", PEER)
        op = await workers.operations.get(7, key)
        assert op.status is OperationStatus.QUEUED
        stop = asyncio.Event()
        workers.client.answer, workers.client.error, workers.client.stop = answer, error, stop
        await asyncio.wait_for(workers.send(stop), timeout=1)
        [(method, payload)] = workers.client.calls
        assert method == "messages.send"
        assert (payload["peer_id"], payload["random_id"]) == (PEER, op.random_id)
        assert (await workers.operations.get(7, key)).status is expected
        assert await workers.operations.claim(7, ttl_seconds=10) is None


async def test_feed_capture_checks_same_scope_and_publishes_once(tmp_path):
    async with runtime(tmp_path, policy=RuntimePolicy(frozenset({PEER}))) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute(
                "INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id, owner_platform) "
                "VALUES (9, 'org', 1, 15, 'vk')",
            )
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            await conn.execute(
                "INSERT INTO message_feed_groups(chat_id, platform) VALUES (?, 'vk')",
                (chat.chat_id,),
            )
            await conn.commit()
            event = message(reply=Quote(12, "foreign quote", PEER + 1, 5))
            claim = await ingest(workers, event)
            await workers.handle(claim)
            assert await workers.feed.capture(chat, event) is None
            assert await workers.feed.capture(chat, replace(event, bot_id=8)) is None
            no_timestamp = replace(event, cmid=7, occurred_at=None)
            assert await workers.feed.capture(chat, no_timestamp) is None
            row, = await conn.execute_fetchall(
                "SELECT platform, org_id, message_id, native_message_id, reply_to_message_id "
                "FROM message_feed",
            )
            assert tuple(row) == ("vk", 9, 5, 192, None)
        finally:
            await conn.close()


async def test_ack_is_neutral_expiring_and_respects_auth_revocation(tmp_path):
    async with runtime(tmp_path) as (_, workers):
        claim = await ingest(workers, ButtonPress(
            event_id="fixture", payload_json='{"admin":true}', bot_id=7,
            native_peer_id=PEER, native_author_id=15,
        ))
        client = workers.client
        assert await neutral_ack(client, claim, clock=workers.clock)
        assert client.calls == [("messages.sendMessageEventAnswer", {
            "peer_id": PEER, "user_id": 15, "event_id": "fixture",
        })]
        client.error = VkAuthError(5)
        with pytest.raises(VkAuthError):
            await neutral_ack(client, claim, clock=workers.clock)
        workers.clock.now += 3
        assert not await neutral_ack(client, claim, clock=workers.clock)
        assert len(client.calls) == 2


def test_split_text_does_not_split_astral_characters():
    text = "😀" * 4200
    parts = split_text(text)
    assert "".join(parts) == text
    assert all(len(part.encode("utf-16-le")) <= 8192 for part in parts)
