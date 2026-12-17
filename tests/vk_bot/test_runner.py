from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import aiosqlite
import pytest

from app.db.database import connect, init_db
from app.db.vk_storage.ingress import SQLiteInbox
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations, operation_key
from app.db.vk_storage.review import ReviewRecords
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.services.feed_policy import RETENTION_SECONDS
from app.vk import runner
from app.vk.config import ConfigError, VKConfig
from app.vk.domain import commands
from app.vk.domain.branding import Branding
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.cases import PrivateCases
from app.vk.domain.chat_rules import ChatRules
from app.vk.domain.delivery import ReplyQueue, neutral_ack, split_text
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor, update_sanction_audit
from app.vk.domain.exports import Exports
from app.vk.domain.feed import FeedCapture
from app.vk.domain.logs import LogRoutes
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.portal import PortalStore
from app.vk.domain.rating import ChatRating
from app.vk.domain.relief import Relief
from app.vk.domain.reports import Reports
from app.vk.domain.review import Reviews
from app.vk.domain.roster import Roster
from app.vk.domain.router import Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.domain.settings import ChatSettings
from app.vk.domain.warnings import Warnings
from app.vk.runner import RuntimePolicy, Workers, check_schema, run_vk
from app.vk.transport.errors import VkAuthError, VkUnknownOutcome
from app.vk.transport.events import (
    CHAT_BASE,
    ButtonPress,
    ClientCapabilities,
    Delivery,
    DirectMessagePermission,
    IncomingEdit,
    IncomingMessage,
    MemberChange,
    OutgoingMessage,
    Quote,
    ServiceAction,
    normalize_batch,
)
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
        self.dm_permission = {"is_allowed": 1}

    async def call(self, method, params):
        self.calls.append((method, params))
        if self.stop is not None and method != "messages.isMessagesFromGroupAllowed":
            self.stop.set()
        if self.error is not None:
            raise self.error
        if method == "messages.isMessagesFromGroupAllowed":
            return self.dm_permission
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
            feed=FeedCapture(path, bot_id=7, peers=None if policy.self_service else frozenset({PEER}),
                             clock=clock),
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
    assert RuntimePolicy.from_env({"SHIELD_VK_BRANDING_OWNER_ID": "15"}).branding_owner == 15
    with pytest.raises(ConfigError, match="BRANDING_OWNER_ID"):
        RuntimePolicy.from_env({"SHIELD_VK_BRANDING_OWNER_ID": str(PEER)})
    assert RuntimePolicy().csv_upload_host is None
    assert RuntimePolicy.from_env({
        "SHIELD_VK_CSV_UPLOAD_HOST": "CSV.VK.COM",
    }).csv_upload_host == "csv.vk.com"
    with pytest.raises(ConfigError, match="CSV_UPLOAD_HOST"):
        RuntimePolicy.from_env({"SHIELD_VK_CSV_UPLOAD_HOST": "https://csv.vk.com/post"})
    assert RuntimePolicy.from_env({
        "SHIELD_VK_MEDIA_CDN_HOSTS": "asset.USERAPI.COM, image.vkuser.net",
    }).media_cdn_hosts == frozenset({"asset.userapi.com", "image.vkuser.net"})
    with pytest.raises(ConfigError, match="MEDIA_CDN_HOSTS"):
        RuntimePolicy.from_env({"SHIELD_VK_MEDIA_CDN_HOSTS": "*.userapi.com"})


async def test_startup_roles_only_observe_configured_peers(caplog):
    client = Client()
    client.answer = {"count": 1, "items": [{"member_id": -7, "is_admin": True}]}
    with caplog.at_level("INFO", logger=runner.__name__):
        await runner._observe_startup_roles(client, 7, frozenset({PEER, PEER + 1}), asyncio.Event())
    assert [(method, payload["peer_id"]) for method, payload in client.calls] == [
        ("messages.getConversationMembers", PEER),
        ("messages.getConversationMembers", PEER + 1),
    ]
    assert "admin=2 non-admin=0 unknown=0" in caplog.text
    assert "effects unverified" in caplog.text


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
        sent = []
        scheduled = []

        class Publisher:
            def publish(self, *args):
                sent.append(args)

        class Media:
            def schedule(self, ref, item, notice):
                scheduled.append((ref, item.delivery_key, notice))

        workers.media = Media()

        workers.feed = FeedCapture(path, bot_id=7, peers=frozenset({PEER}),
                                   publisher=Publisher(), clock=workers.clock)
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
            workers.clock.now += 45
            assert await workers.feed.capture(chat, claim) is None
            claim = await workers.inbox.claim(7, ttl_seconds=45)
            await workers.handle(claim)
            assert len(scheduled) == 1
            assert (scheduled[0][0], scheduled[0][2].message_id) == (chat, 5)
            # A replay or a duplicate original cannot publish or schedule media again.
            await workers.handle(claim)
            claim = await ingest(workers, event, "same-original")
            await workers.handle(claim)
            assert await workers.feed.capture(chat, claim) is None
            assert sent == [(chat.chat_id, 9, 5, 0)]
            assert len(scheduled) == 1
            foreign = await ingest(workers, replace(event, bot_id=8, cmid=6))
            assert await workers.feed.capture(chat, foreign) is None
            no_timestamp = replace(event, cmid=7, occurred_at=None)
            claim = await ingest(workers, no_timestamp, "no-ts")
            assert await workers.feed.capture(chat, claim) is None
            row, = await conn.execute_fetchall(
                "SELECT platform, org_id, message_id, native_message_id, reply_to_message_id "
                "FROM message_feed",
            )
            assert tuple(row) == ("vk", 9, 5, 192, None)
            await conn.execute(
                "INSERT INTO message_feed(chat_id, message_id, org_id, created_at, text) "
                "VALUES (-100, 5, 9, 100, 'TG')",
            )
            await conn.commit()
            workers.clock.now = 100 + RETENTION_SECONDS
            assert await workers.feed.prune() == 1
            remaining, = await conn.execute_fetchall("SELECT platform FROM message_feed")
            assert remaining[0] == "telegram"
        finally:
            await conn.close()


@pytest.mark.parametrize("mode", ["valid", "other_peer", "other_bot", "author", "random_id",
                                  "no_cmid", "wrong_text", "stale", "pre_dispatch", "menu"])
async def test_E07_outbound_echo_only_settles_exact_uncertain_plain_send(tmp_path, mode):
    async def handler(*_args):
        pytest.fail("Outbound echo reached command handling")

    policy = RuntimePolicy(frozenset({PEER, PEER + 1}), True, True)
    async with runtime(tmp_path, handler=handler, policy=policy) as (_, workers):
        operations = workers.operations
        addressing = {"peer_ids": [PEER]} if mode == "menu" else {"peer_id": PEER}
        op = await operations.put(7, "candidate", peer_id=PEER, method="messages.send",
                                  params=addressing | {"message": "confirmation"}, deadline=150)
        if mode != "pre_dispatch":
            reservation = await operations.claim(7, ttl_seconds=30)
            assert await operations.begin_dispatch(reservation)
            assert await operations.finish(reservation, outcome=OperationStatus.UNKNOWN)
        event = OutgoingMessage(
            bot_id=8 if mode == "other_bot" else 7,
            native_peer_id=PEER + (mode == "other_peer"),
            native_author_id=15 if mode == "author" else -7,
            random_id=op.random_id + (mode == "random_id"),
            cmid=None if mode == "no_cmid" else 5,
            occurred_at=99 if mode == "stale" else 101,
            text="other content" if mode == "wrong_text" else "confirmation",
        )
        await workers.handle(await ingest(workers, event))
        expected = {"valid": OperationStatus.SUCCEEDED, "pre_dispatch": OperationStatus.QUEUED}
        assert (await operations.get(7, "candidate")).status is expected.get(
            mode, OperationStatus.UNKNOWN,
        )
        assert not workers.client.calls


def wire_message(kind="message_new", **fields):
    message_data = {
        "peer_id": PEER, "from_id": 15, "date": 100, "text": "", "id": 192,
        "conversation_message_id": 5,
    } | fields
    obj = {"message": message_data} if kind == "message_new" else message_data
    return normalize_batch([{"type": kind, "group_id": 7, "object": obj}],
                            group_id=7, generation=1, from_ts="40", to_ts="41")


async def test_vk_feed_captures_own_echo_only_in_linked_allowed_conversation(tmp_path):
    async def handler(*_args):
        pytest.fail("Community messages are not incoming commands")

    async with runtime(tmp_path, handler=handler) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        db = await connect(path)
        try:
            await db.execute("INSERT INTO portal_orgs VALUES (9,17,'fixture',100,'vk')")

            async def echo(cmid, peer=PEER, *, date=100):
                delivery, = wire_message(
                    "message_reply", from_id=-7, peer_id=peer, date=date,
                    conversation_message_id=cmid, text="/start", id=0,
                )
                claim = await ingest(workers, delivery.event, delivery.delivery_key)
                await workers.handle(claim)
                assert not await workers.inbox.owns_claim(claim)

            await db.commit()
            await echo(5)  # Not linked yet.
            await db.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            await db.execute("INSERT INTO message_feed_groups(chat_id,platform) VALUES (?,'vk')",
                             (chat.chat_id,))
            await db.commit()
            await echo(6, peer=15)  # DM.
            await echo(7, peer=PEER + 1)  # Not allowlisted.
            await echo(8, date=161)  # Beyond the permitted clock skew.
            await echo(9)
            assert list(map(tuple, await db.execute_fetchall(
                "SELECT message_id, org_id, user_id, text FROM message_feed",
            ))) == [(9, 9, -7, "/start")]
            assert not workers.client.calls
        finally:
            await db.close()


@pytest.mark.parametrize("mode", ["match", "stale", "foreign", "keyboard", "ambiguous", "running"])
async def test_E08_own_edit_only_reconciles_unambiguous_plain_text(tmp_path, mode):
    async with runtime(tmp_path) as (_, workers):
        operations = workers.operations
        params = {"peer_id": PEER, "cmid": 5, "message": "new text"}
        if mode == "keyboard":
            params["keyboard"] = "{}"
        for key in (["edit-1", "edit-2"] if mode == "ambiguous" else ["edit-1"]):
            await operations.put(7, key, peer_id=PEER, method="messages.edit", params=params,
                                 deadline=150)
            claim = await operations.claim(7, method="messages.edit", ttl_seconds=30)
            assert await operations.begin_dispatch(claim)
            if mode != "running":
                assert await operations.finish(claim, outcome=OperationStatus.UNKNOWN)
        delivery, = wire_message("message_edit", from_id=-7, text="new text", date=90,
                                 update_time=99 if mode == "stale" else 101,
                                 conversation_message_id=6 if mode == "foreign" else 5)
        await workers.handle(await ingest(workers, delivery.event, delivery.delivery_key))
        expected = {"match": OperationStatus.SUCCEEDED, "running": OperationStatus.RUNNING}
        assert (await operations.get(7, "edit-1")).status is expected.get(
            mode, OperationStatus.UNKNOWN,
        )
        assert not workers.client.calls


async def mark_feed(conn, chat):
    await conn.execute(
        "INSERT OR IGNORE INTO portal_orgs(id,name,created_at,owner_telegram_id,owner_platform) "
        "VALUES (9,'org',1,15,'vk'), (10,'next',1,15,'vk')",
    )
    await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
    await conn.execute("INSERT INTO message_feed_groups(chat_id,platform) VALUES (?,'vk')",
                       (chat.chat_id,))
    await conn.commit()


@pytest.mark.parametrize("attachment,label", [
    ("video", "Видео VK"), ("doc", "Документ VK"), ("gif", "Анимация VK"),
    ("audio", "Аудио VK"), ("audio_message", "Голосовое сообщение VK"),
    ("video_message", "Вложение VK"), ("sticker", "Стикер VK"), ("poll", "Опрос VK"),
    ("geo", "Место VK"), ("contact", "Вложение VK"), ("dice", "Вложение VK"),
    ("link", "Ссылка VK"),
])
@pytest.mark.parametrize("caption", ["", "caption"])
async def test_E12_E24_capture_only_safe_attachment_metadata(tmp_path, attachment, label, caption):
    async with runtime(tmp_path, policy=RuntimePolicy(frozenset({PEER}))) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        async with aiosqlite.connect(path) as conn:
            await mark_feed(conn, chat)
            details = {"phone": "5551234", "url": "https://example.test/private", "title": "PII"}
            fields = ({"geo": {"coordinates": "50.0, 40.0"}} if attachment == "geo" else {
                "attachments": [{"type": attachment, attachment: details}],
            })
            delivery, = wire_message(text=caption, **fields)
            await workers.handle(await ingest(workers, delivery.event, delivery.delivery_key))
            assert await conn.execute_fetchall(
                "SELECT text, is_content_label, media_type, media FROM message_feed",
            ) == [(caption or label, int(not caption), None, None)]
            assert not workers.client.calls


async def test_T10_vk_original_uses_the_same_global_feed_budget_as_tg(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        async with aiosqlite.connect(path) as conn:
            await mark_feed(conn, chat)
            await conn.execute("""WITH RECURSIVE seq(n) AS (
                SELECT 1 UNION ALL SELECT n + 1 FROM seq WHERE n < 20000
            ) INSERT INTO message_feed(chat_id,message_id,org_id,created_at)
              SELECT -1001,n,9,n / 2000 FROM seq""")
            await conn.commit()
            await workers.handle(await ingest(workers, message()))
            counts = dict(await conn.execute_fetchall(
                "SELECT platform, count(*) FROM message_feed GROUP BY platform",
            ))
            assert counts == {"telegram": 19900, "vk": 1}
            assert await conn.execute_fetchall("SELECT total FROM message_feed_budget") == [
                (sum(counts.values()),),
            ]


async def test_E01_E06_E08_E38_and_rebind_never_rewrite_original(tmp_path):
    handled = []

    async def handler(claim, chat):
        handled.append((type(claim.event), chat.peer_kind))
        return ()

    async with runtime(tmp_path, handler=handler) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        dm = await workers.store.allocate_chat(15, "dm")
        async with aiosqlite.connect(path) as conn:
            await mark_feed(conn, chat)
            await mark_feed(conn, dm)
            await workers.handle(await ingest(workers, message(text="original"), "original"))
            await workers.handle(await ingest(workers, message(native_peer_id=15), "private"))
            assert not wire_message("message_edit", text="foreign edit")
            own_edit, = wire_message("message_edit", from_id=-7, text="own edit", update_time=101)
            assert type(own_edit.event) is IncomingEdit
            await workers.handle(await ingest(workers, own_edit.event, own_edit.delivery_key))
            await conn.execute("UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
            await conn.commit()
            await workers.handle(await ingest(workers, message(text="replayed"), "new-delivery"))
            assert await conn.execute_fetchall(
                "SELECT chat_id, org_id, message_id, text FROM message_feed",
            ) == [(chat.chat_id, 9, 5, "original")]
            assert not await conn.execute_fetchall("SELECT * FROM message_feed_edits")
            assert handled == [(IncomingMessage, "conversation"), (IncomingMessage, "dm"),
                               (IncomingMessage, "conversation")]
            install_router(path, workers)
            for action in ("chat_photo_update", "chat_photo_remove"):
                delivery, = wire_message(action={"type": action}, text="service")
                await workers.handle(await ingest(workers, delivery.event, delivery.delivery_key))
            assert not workers.client.calls
            assert not await workers.store.recent_events(chat)
            assert not await conn.execute_fetchall("SELECT * FROM portal_avatars")
            assert await conn.execute_fetchall("SELECT text FROM message_feed") == [("original",)]


async def test_E47_failed_handler_dead_letters_and_continues_without_leaking(tmp_path, caplog):
    stop, calls = asyncio.Event(), []

    async def handler(claim, _chat):
        calls.append(claim.delivery_key)
        if claim.delivery_key == "broken":
            raise RuntimeError("secret sensitive text")
        stop.set()
        return ()

    async with runtime(tmp_path, handler=handler) as (path, workers):
        for key, cmid in [("broken", 1), ("healthy", 2)]:
            claim = await ingest(workers, message(cmid=cmid), key)
            assert await workers.inbox.release_claim(claim)
        await asyncio.wait_for(workers.process(stop), timeout=2)
        assert calls == ["broken", "healthy"]
        assert not workers.client.calls and "secret" not in caplog.text
        async with aiosqlite.connect(path) as conn:
            assert await conn.execute_fetchall(
                "SELECT status, diagnostic, payload FROM vk_inbox ORDER BY delivery_key",
            ) == [("dead", "processing_failed", None), ("done", None, None)]


async def test_T21_shutdown_drains_claim_and_releases_poll_lease(tmp_path, monkeypatch):
    stop, claimed, poll_waiting, drained = (asyncio.Event() for _ in range(4))
    closed = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            closed.append("http")

    class Poller:
        def __init__(self, _client, inbox, lease):
            self.inbox = inbox
            self.lease = lease

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            closed.append("poller")

        async def step(self):
            cursor = (await self.inbox.poll_state(self.lease)).cursor
            result = await self.inbox.commit(self.lease, PollCommit(
                cursor, "41", (Delivery("durable", PEER, message()),),
            ))
            assert result is CommitResult.COMMITTED
            try:
                poll_waiting.set()
                await asyncio.Future()
            finally:
                closed.append("request")

    async def handle(self, claim):
        claimed.set()
        await stop.wait()
        assert await self.inbox.finish(claim)
        drained.set()

    async def ready(*_args):
        return SimpleNamespace(configured=True)

    monkeypatch.setattr(runner.aiohttp, "ClientSession", lambda **_kw: Session())
    monkeypatch.setattr(runner, "VkClient", lambda *_args: Client())
    monkeypatch.setattr(runner, "LongPoll", Poller)
    monkeypatch.setattr(runner, "probe_readiness", ready)
    monkeypatch.setattr(Workers, "handle", handle)
    async with runtime(tmp_path) as (path, _):
        config = VKConfig(enabled=True, group_id=7, token="fixture", database_path=path)
        task = asyncio.create_task(run_vk(config, RuntimePolicy(), stop))
        try:
            await asyncio.wait_for(asyncio.gather(claimed.wait(), poll_waiting.wait()), timeout=3)
        finally:
            stop.set()
            assert await asyncio.wait_for(task, timeout=3) == 0
        assert drained.is_set() and closed == ["request", "poller", "http"]
        inbox = SQLiteInbox(path)
        lease = await inbox.acquire(7, ttl_seconds=10)
        assert lease is not None
        try:
            assert (await inbox.poll_state(lease)).cursor.ts == "41"
            assert await inbox.claim(7, ttl_seconds=10) is None
        finally:
            await inbox.release(lease)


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
        workers.clock.now += 60
        assert not await neutral_ack(client, claim, clock=workers.clock)
        assert len(client.calls) == 2


def test_split_text_does_not_split_astral_characters():
    text = "😀" * 4200
    parts = split_text(text)
    assert "".join(parts) == text
    assert all(len(part.encode("utf-16-le")) <= 8192 for part in parts)


async def send_one(workers, result):
    stop = asyncio.Event()
    workers.client.answer, workers.client.stop = result, stop
    try:
        await asyncio.wait_for(workers.send(stop), timeout=2)
    finally:
        workers.client.stop = None
    return workers.client.calls[-1]


def dm_permission(allowed):
    return DirectMessagePermission(
        bot_id=7, native_peer_id=15, native_author_id=15, allowed=allowed,
    )


@pytest.mark.parametrize("mode", ["denied", "malformed", "revoked_during_probe", "allowed"])
async def test_worker_probes_dm_before_dispatch(tmp_path, monkeypatch, mode):
    async def idle(stop, _delay):
        stop.set()

    async def reply(_claim, _chat):
        return ("confirmation",)

    monkeypatch.setattr(runner, "_pause", idle)
    async with runtime(tmp_path, handler=reply) as (_, workers):
        await workers.handle(await ingest(workers, message(native_peer_id=15)))
        workers.client.dm_permission = {"is_allowed": {"denied": 0, "malformed": True}.get(mode, 1)}
        original = workers.client.call

        async def call(method, params):
            if method == "messages.isMessagesFromGroupAllowed" and mode == "revoked_during_probe":
                await workers.handle(await ingest(workers, dm_permission(False), "revoked"))
            return await original(method, params)

        workers.client.call = call
        await asyncio.wait_for(workers.send(asyncio.Event()), timeout=2)
        assert workers.client.calls[0] == ("messages.isMessagesFromGroupAllowed", {
            "group_id": 7, "user_id": 15,
        })
        sent = [params for method, params in workers.client.calls if method == "messages.send"]
        assert len(sent) == int(mode == "allowed")
        if sent:
            assert sent[0]["peer_id"] == 15
        op = await workers.operations.get(7, operation_key("inbox-reply", "fixture", "0", 15))
        assert op.status is (OperationStatus.SUCCEEDED if sent else OperationStatus.FAILED)


async def test_dm_deny_cancels_only_unsent_replies_in_its_group_and_peer(tmp_path):
    async with runtime(tmp_path) as (_, workers):
        operations = workers.operations
        for group, peer, key in [(7, 15, "running"), (7, 15, "claimed"), (7, 15, "queued"),
                                 (8, 15, "other-bot"), (7, 16, "other-peer")]:
            await operations.put(group, key, peer_id=peer, method="messages.send",
                                 params={"peer_id": peer, "message": "fixture"}, deadline=175)
        active = await operations.claim(7, method="messages.send", ttl_seconds=40)
        assert await operations.begin_dispatch(active)
        claimed = await operations.claim(7, method="messages.send", ttl_seconds=40)

        denied = await ingest(workers, dm_permission(False), "denied")
        await workers.handle(denied)
        assert not await workers.inbox.owns_claim(denied)
        assert await operations.begin_dispatch(claimed) is None
        assert (await operations.get(7, "running")).status is OperationStatus.RUNNING
        assert (await operations.get(7, "claimed")).status is OperationStatus.FAILED
        assert (await operations.get(7, "queued")).status is OperationStatus.FAILED
        assert (await operations.get(8, "other-bot")).status is OperationStatus.QUEUED
        assert (await operations.get(7, "other-peer")).status is OperationStatus.QUEUED
        assert not await workers._dm_allowed(15)
        assert not workers.client.calls

        await workers.handle(await ingest(workers, dm_permission(True), "allowed"))
        assert not workers.client.calls  # allow itself is not a request to send.
        workers.client.dm_permission = {"is_allowed": 0}
        assert not await workers._dm_allowed(15)  # allow does not replace the live probe.
        assert len(workers.client.calls) == 1
        assert (await operations.get(7, "queued")).status is OperationStatus.FAILED


def install_router(path, workers):
    directory = Directory(workers.client, workers.store, clock=workers.clock)
    workers.private_cases = PrivateCases(path, directory, clock=workers.clock)
    moderator = Moderator(workers.store, clock=workers.clock)
    portal = PortalStore(path, bot_id=7, clock=workers.clock)
    reviews = Reviews(workers.store, directory, ReviewRecords(path, clock=workers.clock),
                      peers=workers.policy.peers, linked_peers=workers.policy.self_service)
    workers.handler = Router(
        workers.store, directory, moderator, portal, ButtonRegistry(bot_id=7),
        reviews=reviews,
        records=ModerationRecords(path, clock=workers.clock),
        rules=ChatRules(path, clock=workers.clock),
        rating=ChatRating(path, bot_id=7, clock=workers.clock),
        warnings=Warnings(path, directory, clock=workers.clock),
        chat_settings=ChatSettings(path, clock=workers.clock),
        roster=Roster(path, directory, clock=workers.clock),
        reports=Reports(path, directory, clock=workers.clock),
        logs=LogRoutes(path, workers.store, directory, peers=workers.policy.peers,
                       clock=workers.clock),
        branding=Branding(path, bot_id=7, owner_id=workers.policy.branding_owner,
                          clock=workers.clock),
        relief=Relief(path, directory, clock=workers.clock),
    )


@pytest.mark.parametrize("action,member,state,peer_delta,expires,enabled,title", [
    ("chat_kick_user", -7, "kicked", 0, False, False, "Snapshot"),
    ("chat_kick_user", -7, "in", 0, False, True, "Snapshot"),
    ("chat_kick_user", -7, "kicked", 1, False, True, None),
    ("chat_kick_user", -7, "kicked", 0, True, True, None),
    ("chat_kick_user", -7, None, 0, False, True, "Snapshot"),
    ("chat_kick_user", 15, "kicked", 0, False, True, None),
    ("chat_invite_user", -7, "in", 0, False, True, "Snapshot"),
    ("chat_invite_user_by_link", -7, "left", 0, False, False, "Snapshot"),
    ("chat_title_update", None, "left", 0, False, True, "Snapshot"),
    ("chat_pin_message", None, "left", 0, False, True, None),
])
async def test_service_event_uses_current_scoped_snapshot(
    tmp_path, action, member, state, peer_delta, expires, enabled, title,
):
    async with runtime(tmp_path) as (path, workers):
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        other = await ScopedStore.open(path, bot_id=8)
        try:
            isolated = await other.allocate_chat(PEER, "conversation", title="Other group")
            await workers.store.update_chat(source, enabled=not action.startswith("chat_invite"))
            attrs = dict(bot_id=7, native_peer_id=PEER, native_author_id=15, cmid=5,
                         text="not an original", action=action, title="Untrusted hint")
            event = (ServiceAction(**attrs) if member is None
                     else MemberChange(**attrs, member_id=member))

            async def get_snapshot(method, params):
                assert method == "messages.getConversationsById"
                assert params == {"peer_ids": [PEER]}
                if expires:
                    workers.clock.now += 45
                return {"count": 1, "items": [{
                    "peer": {"type": "chat", "id": PEER + peer_delta},
                    "chat_settings": {"state": state, "title": "Snapshot"},
                }]}

            workers.client.call = get_snapshot
            await workers.handle(await ingest(workers, event))
            chat = await workers.store.get_chat(source)
            assert chat.enabled is enabled and chat.title == title
            assert chat.org_id is None
            assert await workers.store.get_user(source, UserRef("vk", 15)) is None
            assert await workers.store.recent_events(source) == []
            assert await workers.operations.claim(7, ttl_seconds=1) is None
            assert (await other.get_chat(isolated)).title == "Other group"
        finally:
            await other.close()


@pytest.mark.parametrize("mode", ["ok", "unset", "wrong_owner", "group", "fenced"])
async def test_branding_is_shared_but_only_vk_owner_dm_can_write(tmp_path, monkeypatch, mode):
    owner = {"unset": None, "wrong_owner": 16}.get(mode, 15)
    policy = replace(TEST_POLICY, branding_owner=owner)
    async with runtime(tmp_path, policy=policy) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        peer = PEER if mode == "group" else 15
        claim = await ingest(workers, message(native_peer_id=peer, text="/change_name Новый Щит"))
        if mode == "fenced":
            # Supersede the claim after dispatch_command has verified the owner.
            previous = Branding.authorize_owner

            async def authorize(self, event, chat):
                allowed = await previous(self, event, chat)
                workers.clock.now = claim.expires_at
                return allowed

            monkeypatch.setattr(Branding, "authorize_owner", authorize)
        await workers.handle(claim)
        conn = await connect(path)
        try:
            rows = await conn.execute_fetchall("SELECT name FROM project_branding")
            assert [row[0] for row in rows] == (["Новый Щит"] if mode == "ok" else [])
            if mode != "fenced":
                method, payload = await send_one(workers, 34)
                assert method == "messages.send" and payload["peer_id"] == peer
                assert ("Название сообщества VK прежнее" in payload["message"]) == (mode == "ok")
            else:
                assert await workers.operations.get(7, operation_key(
                    "inbox-reply", claim.delivery_key, "0", peer,
                )) is None
            if mode == "ok":
                workers.clock.now += 3
                start = await ingest(workers, message(text="/start", cmid=6), "branding-start")
                await workers.handle(start)
                _, payload = await send_one(workers, 35)
                assert payload["message"].startswith("Новый Щит —")
        finally:
            await conn.close()


@pytest.mark.parametrize("callback", [True, False])
async def test_dm_portal_delivers_only_to_author_without_persisting_code(
    tmp_path, monkeypatch, callback,
):
    peer = 15
    caps = ClientCapabilities(True, True, ("callback",)) if callback else ClientCapabilities()
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)

        async def start(incoming_cmid, prompt_cmid, key):
            claim = await ingest(workers, message(
                native_peer_id=peer, cmid=incoming_cmid, text="/start", capabilities=caps,
            ), key=key)
            await workers.handle(claim)
            method, payload = await send_one(workers, [{
                "peer_id": peer, "message_id": 991, "conversation_message_id": prompt_cmid,
            }])
            assert method == "messages.send" and payload["peer_ids"] == [peer]
            return payload

        def choose(prompt, prompt_cmid, index, key):
            if callback:
                button = json.loads(prompt["keyboard"])["buttons"][0][index]["action"]
                return ButtonPress(bot_id=7, native_peer_id=peer, native_author_id=peer,
                                   cmid=prompt_cmid, event_id=key, payload_json=button["payload"])
            assert "Ответьте на это сообщение номером" in prompt["message"]
            return message(native_peer_id=peer, cmid=prompt_cmid + 1, text=str(index + 1),
                           reply=Quote(-7, "prompt", peer, prompt_cmid))

        prompt = await start(3, 4, "first-menu")
        create = choose(prompt, 4, 0, "create")
        workers.client.answer = 1
        await workers.handle(await ingest(workers, create, "create"))
        _, created = await send_one(workers, 777)
        assert "Организация создана" in created["message"]
        workers.clock.now += 3
        prompt = await start(6, 7, "next-menu")
        code = choose(prompt, 7, 1, "code")
        operations_before = len(workers.client.calls)

        async def call(method, params):
            workers.client.calls.append((method, params))
            if method != "messages.sendMessageEventAnswer":
                assert not await workers.inbox.owns_claim(claim)
            return {"is_allowed": 1} if method.endswith("Allowed") else 778

        workers.client.call = call
        claim = await ingest(workers, code, "code")
        await workers.handle(claim)
        methods = workers.client.calls[operations_before:]
        assert [method for method, _ in methods] == (
            ["messages.sendMessageEventAnswer"] if callback else []
        ) + ["messages.isMessagesFromGroupAllowed", "messages.send"]
        assert methods[-1][1]["peer_id"] == peer
        conn = await connect(path)
        try:
            stored, = await conn.execute_fetchall("SELECT code, telegram_id FROM portal_codes")
            assert stored[1] == peer and stored[0] in methods[-1][1]["message"]
            rows = await conn.execute_fetchall("SELECT params_json FROM vk_operations")
            assert all(stored[0] not in (row[0] or "") for row in rows)
            assert not await conn.execute_fetchall("SELECT 1 FROM message_feed")
        finally:
            await conn.close()
        await workers.handle(claim)
        assert workers.client.calls[operations_before:] == methods


async def test_portal_create_rolls_back_if_confirmation_cannot_be_queued(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        install_router(path, workers)
        await workers.handle(await ingest(workers, message(
            native_peer_id=15, text="/start",
        ), "start"))
        await send_one(workers, [{"peer_id": 15, "message_id": 90, "conversation_message_id": 6}])
        claim = await ingest(workers, message(
            native_peer_id=15, cmid=7, text="1", reply=Quote(-7, "prompt", 15, 6),
        ), "create")

        def fail(*args, **kwargs):
            raise RuntimeError("could not enqueue")

        monkeypatch.setattr(SQLiteOperations, "put_in_transaction", staticmethod(fail))
        with pytest.raises(RuntimeError, match="could not enqueue"):
            await workers.handle(claim)
        assert await workers.inbox.owns_claim(claim)
        conn = await connect(path)
        try:
            assert not await conn.execute_fetchall("SELECT 1 FROM portal_orgs")
            assert not await conn.execute_fetchall("SELECT 1 FROM portal_members")
        finally:
            await conn.close()


async def test_rules_public_read_and_fenced_moderator_write(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        admin, expire = False, False
        provider_call = workers.client.call

        async def call(method, params):
            if method == "messages.getConversationMembers":
                assert params["peer_id"] == PEER
                if expire:
                    workers.clock.now += 45
                return {"count": 1, "items": [
                    {"member_id": 15, "is_admin": admin, "is_owner": False},
                ]}
            return await provider_call(method, params)

        workers.client.call = call
        content = '/setrules <b>Текст</b> и <a href="https://example.com/a">ссылка</a>'

        async def command(text, seq):
            workers.clock.now += 3
            claim = await ingest(workers, message(text=text, cmid=seq), f"cmd-{seq}")
            await workers.handle(claim)
            return claim

        await command(content, 1)
        _, error = await send_one(workers, 701)
        assert "нет прав" in error["message"]
        admin = True
        claim = await command(content, 2)
        assert not await workers.inbox.owns_claim(claim)
        _, saved = await send_one(workers, 702)
        assert "Правила опубликованы" in saved["message"]
        admin = False
        await command("/rules", 3)
        _, rules = await send_one(workers, 703)
        assert "Текст и ссылка (https://example.com/a)" in rules["message"]
        assert "<b>" not in rules["message"]
        admin = True
        await command("/setrules clear", 4)
        _, cleared = await send_one(workers, 704)
        assert "больше не показываются" in cleared["message"]
        expire = True
        await command(content, 5)
        assert await workers.operations.claim(7, ttl_seconds=1) is None
        source = await workers.store.resolve_chat(PEER)
        assert await ChatRules(path).get(source, 7) == (
            "В этом чате пока не опубликовали правила.",
        )


async def test_rating_uses_vk_history_and_checks_switch_before_parse(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        other = await ScopedStore.open(path, bot_id=8)
        try:
            foreign = await other.allocate_chat(PEER, "conversation")
        finally:
            await other.close()
        conn = await connect(path)
        try:
            await conn.executemany(
                """INSERT INTO punishments(platform,chat_id,user_id,kind,source,created_at)
                   VALUES (?,?,15,?,'manual',?)""",
                [("telegram", -1001, "ban", 92), ("vk", source.chat_id, "warn", 93),
                 ("vk", foreign.chat_id, "kick", 94)],
            )
            await conn.commit()
        finally:
            await conn.close()
        provider_call = workers.client.call

        async def call(method, params):
            if method == "messages.getConversationMembers":
                return {"count": 1, "items": [{"member_id": 15, "is_admin": True}]}
            return await provider_call(method, params)

        workers.client.call = call

        async def command(text, seq):
            workers.clock.now += 3
            claim = await ingest(workers, message(text=text, cmid=seq), f"rating-{seq}")
            await workers.handle(claim)
            assert not await workers.inbox.owns_claim(claim)
            _, answer = await send_one(workers, 701)
            return answer["message"]

        answer = await command("/rating 15", 1)
        assert "В этом чате: 3/100" in answer and "По всем чатам VK: 6.75/100" in answer
        assert "выключен" in await command("/ratingsettings lookup off", 2)
        assert "отключили просмотр" in await command("/rating malformed target", 3)
        assert "не поддерживается" in await command("/ratingsettings join on", 4)
        assert "включён" in await command("/ratingsettings lookup on", 5)
        assert "Чей рейтинг показать?" in await command("/rating malformed target", 6)


@pytest.mark.parametrize("text", [
    "/off", "/stopword add Fixture", "/staffadd 16 auditor", "/wl add -9",
])
@pytest.mark.parametrize("race", ["expired", "moved", "enqueue_failed", "none"])
async def test_setting_requires_fresh_scope_and_atomic_reply(tmp_path, monkeypatch, race, text):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        await workers.store.update_chat(source, mode="auto")
        calls = 0

        async def call(method, params):
            nonlocal calls
            calls += 1
            assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
            if race == "expired" and calls == 1:
                workers.clock.now += 45
            if race == "moved" and calls == 1:
                conn = await connect(path)
                try:
                    await conn.execute(
                        "INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id) "
                        "VALUES (9, 'destination', 1, 21)",
                    )
                    await conn.execute(
                        "UPDATE chats SET org_id=9 WHERE chat_id=?", (source.chat_id,),
                    )
                    await conn.commit()
                finally:
                    await conn.close()
            return {"count": 2, "items": [
                {"member_id": 15, "is_admin": True}, {"member_id": 16},
            ]}

        workers.client.call = call
        claim = await ingest(workers, message(text=text))
        if race == "enqueue_failed":
            def fail(*args, **kwargs):
                raise RuntimeError("could not enqueue")

            monkeypatch.setattr(SQLiteOperations, "put_in_transaction", staticmethod(fail))
            with pytest.raises(RuntimeError, match="could not enqueue"):
                await workers.handle(claim)
            assert await workers.inbox.owns_claim(claim)
        else:
            await workers.handle(claim)
        settings = await workers.store.get_chat(source)
        queued = await workers.operations.claim(7, ttl_seconds=1)
        filters = await workers.store.list_filters(source)
        assert (queued is not None) == (race == "none")
        assert settings.mode == ("off" if race == "none" and text == "/off" else "auto")
        if race == "none" and text.startswith("/stopword"):
            assert [item.options["words"] for item in filters] == [["fixture"]]
        else:
            assert not filters
        staff = await workers.store.get_staff_role(source, UserRef("vk", 16))
        assert staff == ("auditor" if race == "none" and text.startswith("/staffadd") else None)
        rows = await workers.store.list_whitelist(source)
        expected = [-9] if race == "none" and text.startswith("/wl") else []
        assert [row.user_id for row in rows] == expected
        events = await workers.store.recent_events(source)
        assert [row.action for row in events] == (["staff:added"] if staff else [])


async def test_statistics_and_review_pages_use_org_and_ttl_before_limiting(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        source = await workers.store.allocate_chat(PEER, "conversation")
        other = await workers.store.allocate_chat(PEER + 1, "conversation")
        conn = await connect(path)
        try:
            await conn.execute(
                "INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id) "
                "VALUES (9, 'destination', 1, 21)",
            )
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (source.chat_id,))
            await conn.executemany(
                """INSERT INTO events(platform, bot_id, chat_id, org_id, verdict, action,
                                      rule_id, created_at)
                   VALUES ('vk', 7, ?, ?, ?, ?, 'manual', ?)""",
                [(source.chat_id, 9, "allow", "none", 100)] * 510 + [
                    (source.chat_id, 9, "review", "review", 89),
                    (source.chat_id, 9, "review", "review", 90),  # at TTL cutoff
                    (source.chat_id, 9, "review", "review", 91),
                    (source.chat_id, 9, "block", "review", 92),
                    (source.chat_id, 9, "review", "manual:keep", 93),
                    (source.chat_id, None, "review", "review", 99),  # previous scope
                    (other.chat_id, 9, "review", "review", 99),
                ],
            )
            await conn.executemany(
                """INSERT INTO warnings(platform, chat_id, org_id, user_id, created_at, expires_at)
                   VALUES ('vk', ?, ?, 15, 10, ?)""",
                [(source.chat_id, 9, 101), (source.chat_id, 9, 100), (source.chat_id, None, 101)],
            )
            await conn.commit()
        finally:
            await conn.close()
        _, verdicts, warnings, reasons = await workers.store.chat_statistics(source, now=100)
        assert verdicts == {"allow": 510, "review": 4, "block": 1}
        assert warnings == 1 and reasons == [("manual", 515)]
        count, page, entries = await workers.store.open_reviews(
            source, page=1, page_size=1, after=90,
        )
        assert (count, page, [row.created_at for row in entries]) == (2, 1, [92])
        count, page, entries = await workers.store.open_reviews(
            source, page=99, page_size=1, after=90,
        )
        assert (count, page, [row.created_at for row in entries]) == (2, 2, [91])


@pytest.mark.parametrize("mode", ["ok", "staff", "admin", "self", "moved", "enqueue_failed"])
async def test_report_is_private_fenced_and_deduplicated(tmp_path, monkeypatch, mode):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9, 15, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (source.chat_id,))
            if mode == "staff":
                await conn.execute(
                    "INSERT INTO staff(platform, chat_id, user_id, role, created_at) "
                    "VALUES ('vk', ?, 16, 'auditor', 1)", (source.chat_id,),
                )
            await conn.commit()
            if mode == "enqueue_failed":
                await conn.execute(
                    "CREATE TRIGGER fail_reply BEFORE INSERT ON vk_operations "
                    "BEGIN SELECT RAISE(ABORT, 'fixture'); END",
                )
                await conn.commit()

            async def call(method, params):
                assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
                if mode == "moved":
                    await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?",
                                       (source.chat_id,))
                    await conn.commit()
                return {"count": 1, "items": [
                    {"member_id": 16, "is_admin": mode == "admin", "is_owner": False},
                ]}

            workers.client.call = call
            quote = Quote(15 if mode == "self" else 16, "fixture private excerpt", PEER, 3)
            original = message(text="/report  fixture   private reason", reply=quote)
            claim = await ingest(workers, original)
            if mode == "enqueue_failed":
                with pytest.raises(Exception, match="fixture"):
                    await workers.handle(claim)
                assert await workers.inbox.owns_claim(claim)
            else:
                await workers.handle(claim)
                assert not await workers.inbox.owns_claim(claim)

            if mode == "ok":
                workers.clock.now += 3
                await workers.handle(await ingest(workers, replace(original, cmid=6), "duplicate"))
                workers.clock.now += 3
                new = replace(original, cmid=7, reply=replace(quote, cmid=4))
                await workers.handle(await ingest(workers, new, "cooldown"))
                [row] = await workers.store.recent_events(source)
                assert (row.user_id, row.message_id, row.action) == (16, 3, "review")
                reports = await conn.execute_fetchall("SELECT event_id, reporter_id FROM reports")
                assert list(map(tuple, reports)) == [(row.id, 15)]
                texts = await conn.execute_fetchall("SELECT text FROM incident_texts")
                assert [row[0].splitlines() for row in texts] == [
                    ["fixture private reason", "fixture private excerpt"],
                ]
                for key, text in [
                    ("fixture", "Жалоба отправлена"), ("duplicate", "уже пожаловались"),
                    ("cooldown", "Следующую жалобу можно отправить"),
                ]:
                    payloads = await conn.execute_fetchall(
                        "SELECT params_json FROM vk_operations "
                        "WHERE group_id=7 AND operation_key=?",
                        (operation_key("inbox-reply", key, "0", PEER),),
                    )
                    assert len(payloads) == 1 and text in json.loads(payloads[0][0])["message"]
                assert await workers.operations.get(
                    7, operation_key("vk-review-notice", str(row.id), "send", PEER),
                ) is not None
            else:
                assert not await conn.execute_fetchall("SELECT 1 FROM reports")
                assert not await conn.execute_fetchall("SELECT 1 FROM events")
            for row in await conn.execute_fetchall("SELECT * FROM vk_operations"):
                assert "fixture private" not in repr(tuple(row))
        finally:
            await conn.close()


async def test_report_dedup_is_per_message_and_current_org(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9, 15, 'first', 100, 'vk'), "
                               "(10, 15, 'second', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (source.chat_id,))
            await conn.commit()

            async def call(method, params):
                assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
                return {"count": 1, "items": [
                    {"member_id": 16, "is_admin": False, "is_owner": False},
                ]}

            workers.client.call = call
            quote = Quote(16, "text", PEER, 3)

            async def report(cmid, actor, reported=quote):
                await workers.handle(await ingest(workers, message(
                    text="/report", native_author_id=actor, cmid=cmid, reply=reported,
                ), f"report-{cmid}"))

            await report(5, 15)
            await report(6, 17)  # Same CMID: duplicate even with another reporter.
            await conn.execute("UPDATE chats SET org_id=10 WHERE chat_id=?", (source.chat_id,))
            await conn.commit()
            workers.clock.now += 3
            await report(7, 15)  # same CMID and author, but no history from the other org
            workers.clock.now += 60
            await report(8, 15)  # Still a duplicate when the reporter's cooldown has elapsed.
            workers.clock.now += 3  # Pass the general command throttle for the same actor.
            await report(9, 15, replace(quote, cmid=4))
            rows = await conn.execute_fetchall(
                "SELECT org_id, reporter_id, message_id FROM reports ORDER BY id",
            )
            assert list(map(tuple, rows)) == [(9, 15, 3), (10, 15, 3), (10, 15, 4)]
            assert len(await workers.store.recent_events(source)) == 2
        finally:
            await conn.close()


@pytest.mark.parametrize("mode", [
    "ok", "denied", "moved", "moved_before_reply", "lost_role", "expired", "unknown",
])
async def test_case_content_is_ephemeral_and_only_in_callers_dm(tmp_path, monkeypatch, mode):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9, 15, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            await conn.commit()
            event_id = await workers.store.add_event(chat, verdict="review", now=100)
            await conn.execute(
                "INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at) "
                "VALUES ('vk', ?, ?, 'PRIVATE_CASE_BODY', ?)",
                (event_id, chat.chat_id, -3_000_000 if mode == "expired" else 100),
            )
            await conn.commit()
            original = workers.client.call
            probe_done = False
            dm = []

            async def call(method, params):
                nonlocal probe_done
                if method == "messages.getConversationMembers":
                    admin = not (probe_done and mode == "lost_role")
                    return {"count": 1, "items": [{"member_id": 15, "is_admin": admin}]}
                if method == "messages.isMessagesFromGroupAllowed":
                    probe_done = True
                    assert params == {"group_id": 7, "user_id": 15}
                    if mode == "moved":
                        await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?",
                                           (chat.chat_id,))
                        await conn.commit()
                    return {"is_allowed": int(mode != "denied")}
                if params["peer_id"] == 15:
                    dm.append(params)
                    if mode == "unknown":
                        raise VkUnknownOutcome("fixture")
                return await original(method, params)

            workers.client.call = call
            claim = await ingest(workers, message(text=f"/case #{event_id}"))
            await workers.handle(claim)
            await workers.handle(claim)
            assert len(dm) == (1 if mode in {"ok", "unknown", "moved_before_reply"} else 0)
            if dm:
                assert "PRIVATE_CASE_BODY" in dm[0]["message"] and "forward" not in dm[0]
                assert "Сообщение\nPRIVATE_CASE_BODY" in dm[0]["message"]
            rows = await conn.execute_fetchall("SELECT params_json FROM vk_operations")
            assert len(rows) == (0 if mode in {"moved", "lost_role"} else 1)
            assert all("PRIVATE_CASE_BODY" not in row[0] for row in rows)
            if mode == "moved_before_reply":
                await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?", (chat.chat_id,))
                await conn.commit()

                async def end_on_idle(stop, _delay):
                    stop.set()

                monkeypatch.setattr(runner, "_pause", end_on_idle)
                await asyncio.wait_for(workers.send(asyncio.Event()), timeout=2)
                assert not [params for _, params in workers.client.calls if params.get("peer_id")
                            == PEER or params.get("peer_ids") == [PEER]]
                [row] = await conn.execute_fetchall("SELECT status FROM vk_operations")
                assert row[0] == "failed"
            elif rows:
                _, public = await send_one(workers, 34)
                assert public["peer_id"] == PEER and "PRIVATE_CASE_BODY" not in public["message"]
                assert ("Текст сообщения отправлен" in public["message"]) == (mode == "ok")
                assert ("Не удалось подтвердить" in public["message"]) == (mode == "unknown")
        finally:
            await conn.close()


@pytest.mark.parametrize("mode", [
    "ok", "disabled", "denied", "moved", "revoked", "dm_revoked", "unknown",
])
async def test_export_is_private_and_never_replayed(tmp_path, monkeypatch, mode):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9, 15, 'old', 100, 'vk'), "
                               "(10, 15, 'new', 100, 'vk')")

            async def assign(org):
                await conn.execute(
                    "UPDATE chats SET org_id=? WHERE chat_id=?", (org, source.chat_id),
                )
                await conn.commit()

            await assign(9)
            await workers.store.add_event(source, verdict="review", action="old-org", now=90)
            await assign(10)
            await workers.store.add_event(source, verdict="review", action="=FORMULA", now=95)
            await workers.store.add_event(source, verdict="review", action="future", now=1000)
            uploaded, saved, sent = [], [], []
            member_allowed = True
            dm_allowed = mode != "denied"

            async def call(method, params):
                nonlocal dm_allowed
                if method == "messages.getConversationMembers":
                    assert params["peer_id"] == PEER
                    return {"count": 1, "items": [
                        {"member_id": 15, "is_admin": member_allowed},
                    ]}
                if method == "messages.isMessagesFromGroupAllowed":
                    assert params == {"group_id": 7, "user_id": 15}
                    return {"is_allowed": int(dm_allowed)}
                if method == "docs.getMessagesUploadServer":
                    assert params == {"type": "doc", "peer_id": 15}
                    if mode == "moved":
                        await assign(9)
                    if mode == "dm_revoked":
                        dm_allowed = False
                    return {"upload_url": "https://upload.vk.com/path"}
                if method == "docs.save":
                    saved.append(params)
                    return {"type": "doc", "doc": {"owner_id": -7, "id": 37, "access_key": "KEY"}}
                assert method == "messages.send" and params["peer_id"] == 15
                sent.append(params)
                if mode == "unknown":
                    raise VkUnknownOutcome("fixture")
                return 38

            async def upload(endpoint, body):
                nonlocal member_allowed
                assert endpoint == "https://upload.vk.com/path"
                uploaded.append(body)
                member_allowed = mode != "revoked"
                return "fixture-upload-key"

            workers.client.call = call
            if mode != "disabled":
                workers.exports = Exports(path, Directory(workers.client, workers.store),
                                          clock=workers.clock)
                workers.upload_csv = upload
            claim = await ingest(workers, message(text="/export 36h"))
            await workers.handle(claim)
            await workers.handle(claim)
            assert not await workers.inbox.owns_claim(claim)
            assert len(uploaded) == (1 if mode in {"ok", "revoked", "unknown"} else 0)
            assert len(saved) == len(sent) == (1 if mode in {"ok", "unknown"} else 0)
            if uploaded:
                assert b"'=FORMULA" in uploaded[0] and b"old-org" not in uploaded[0]
                assert b"future" not in uploaded[0]
            if sent:
                assert sent[0]["attachment"] == "doc-7_37_KEY" and "forward" not in sent[0]
            rows = await conn.execute_fetchall("SELECT params_json FROM vk_operations")
            assert len(rows) == (1 if mode in {"ok", "denied", "disabled", "unknown"} else 0)
            assert any("Журнал отправлен в личку" in row[0] for row in rows) == (mode == "ok")
            assert any("Не удалось подтвердить" in row[0] for row in rows) == (mode == "unknown")
            assert all("attachment" not in row[0] and "FORMULA" not in row[0] for row in rows)
        finally:
            await conn.close()


@pytest.mark.parametrize("mode", [
    "ok", "unknown", "moved", "no_admin", "left", "other_org", "restart",
])
async def test_log_route_acknowledges_only_confirmed_delivery(tmp_path, monkeypatch, mode):
    dest_peer = PEER + 1
    policy = RuntimePolicy(frozenset({PEER, dest_peer}), True, True)
    async with runtime(tmp_path, policy=policy) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        dest = await workers.store.allocate_chat(dest_peer, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9, 15, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (source.chat_id,))
            if mode != "other_org":
                await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (dest.chat_id,))
            await conn.commit()
            provider_call = workers.client.call
            captured = []

            async def call(method, params):
                if method == "messages.getConversationMembers":
                    admin = params["peer_id"] == PEER or mode != "no_admin"
                    return {"count": 1, "items": [{"member_id": 15, "is_admin": admin}]}
                if method == "messages.getConversationsById":
                    assert params["peer_ids"] == [dest_peer]
                    return {"count": 1, "items": [
                        {"peer": {"id": dest_peer, "type": "chat"},
                         "chat_settings": {"state": "left" if mode == "left" else "in"}},
                    ]}
                captured.append(params)
                return await provider_call(method, params)

            workers.client.call = call
            await workers.handle(await ingest(workers, message(text=f"/setlog {dest_peer}")))
            await send_one(workers, 34)
            allowed = mode in {"ok", "unknown", "moved", "restart"}
            assert await workers.store.resolve_log_chat(source) == (dest if allowed else None)
            if not allowed:
                assert [payload["peer_id"] for payload in captured] == [PEER]
                return
            workers.clock.now += 3
            claim = await ingest(workers, message(text="/testlog", cmid=6), "probe")
            await workers.handle(claim)
            assert not await workers.inbox.owns_claim(claim)
            assert await conn.execute_fetchall(
                "SELECT 1 FROM vk_operations WHERE peer_id=? AND status='queued'", (PEER,),
            ) == []
            if mode == "moved":
                await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?", (dest.chat_id,))
                await conn.commit()
            if mode == "restart":
                workers._menus.clear()
                workers._log_probes.clear()
            key = operation_key("vk-log-probe", "probe", "send", dest_peer)
            if mode in {"ok", "unknown"}:
                result = [{
                    "peer_id": dest_peer, "message_id": 36, "conversation_message_id": 8,
                }] if mode == "ok" else [{"peer_id": PEER, "conversation_message_id": 8}]
                _, payload = await send_one(workers, result)
                assert payload["peer_ids"] == [dest_peer] and "forward" not in payload
                assert (await workers.operations.get(7, key)).status is (
                    OperationStatus.SUCCEEDED if mode == "ok" else OperationStatus.UNKNOWN
                )
                _, follow_up = await send_one(workers, 37)
                assert follow_up.get("peer_id", follow_up.get("peer_ids", [None])[0]) == PEER
                assert ("пришло в беседу" in follow_up["message"]) == (mode == "ok")
                assert ("Не удалось подтвердить" in follow_up["message"]) == (mode == "unknown")
            else:
                stop = asyncio.Event()
                original_call = workers.operations.finish

                async def finish(dispatch, **kwargs):
                    result = await original_call(dispatch, **kwargs)
                    stop.set()
                    return result

                workers.operations.finish = finish
                begin = workers.operations.begin_dispatch

                async def begin_dispatch(claim, **kwargs):
                    dispatch = await begin(claim, **kwargs)
                    if dispatch is None:
                        stop.set()
                    return dispatch

                workers.operations.begin_dispatch = begin_dispatch
                await asyncio.wait_for(workers.send(stop), timeout=1)
                assert len(captured) == 1
                assert (await workers.operations.get(7, key)).status is OperationStatus.FAILED
        finally:
            await conn.close()


@pytest.mark.parametrize("mode", ["ok", "group", "missing", "moved", "unauthorized", "reply"])
async def test_nickname_is_resolved_only_as_current_scoped_user(tmp_path, monkeypatch, mode):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (9, 15, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            await conn.commit()
            resolve_calls = []
            original = workers.client.call

            async def call(method, params):
                if method == "utils.resolveScreenName":
                    resolve_calls.append(params)
                    if mode == "moved":
                        await conn.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?",
                                           (chat.chat_id,))
                        await conn.commit()
                    return {"type": "group" if mode == "group" else "user", "object_id": 16}
                if method == "messages.getConversationMembers":
                    assert params["peer_id"] == PEER
                    members = [{"member_id": 15, "is_admin": mode != "unauthorized"}]
                    if mode != "missing":
                        members.append({"member_id": 16})
                    return {"count": len(members), "items": members}
                return await original(method, params)

            workers.client.call = call
            claim = await ingest(workers, message(
                text="/staffadd mod @Member",
                reply=Quote(16, "original", PEER, 5) if mode == "reply" else None,
            ))
            await workers.handle(claim)
            await send_one(workers, 34)
            assert await workers.store.get_staff_role(chat, UserRef("vk", 16)) == (
                "moderator" if mode in {"ok", "reply"} else None
            )
            assert resolve_calls == ([] if mode in {"unauthorized", "reply"} else [
                {"screen_name": "Member"},
            ])
        finally:
            await conn.close()


async def test_manual_warning_is_local_and_replay_safe(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        source = await workers.store.allocate_chat(PEER, "conversation")
        await workers.store.update_chat(source, max_warnings=1)
        provider_call = workers.client.call
        protected = True

        async def call(method, params):
            if method == "messages.getConversationMembers":
                assert params["peer_id"] == PEER
                return {"count": 3, "items": [
                    {"member_id": -7, "is_admin": True}, {"member_id": 15, "is_admin": True},
                    {"member_id": 16, "is_admin": protected, "is_owner": False},
                ]}
            assert method == "messages.send"
            return await provider_call(method, params)

        workers.client.call = call

        async def command(text, seq):
            workers.clock.now += 3
            claim = await ingest(workers, message(
                text=text, cmid=seq, reply=Quote(16, "original", PEER, 5),
            ), f"warn-command-{seq}")
            await workers.handle(claim)
            await workers.handle(claim)
            _, answer = await send_one(workers, 701)
            return answer["message"]

        assert "не удалось" in (await command("/warn", 6)).lower()
        protected = False
        assert "применён только варн" in await command("/warn fixture reason", 7)
        conn = await connect(path)
        try:
            assert [tuple(row) for row in await conn.execute_fetchall(
                "SELECT user_id, message_id, action FROM events",
            )] == [(16, 5, "manual:warn")]
            assert "Всего снято: 1" in await command("/unwarn", 8)
            assert [tuple(row) for row in await conn.execute_fetchall(
                "SELECT kind, revoked_at IS NOT NULL FROM punishments",
            )] == [("warn", 1)]
        finally:
            await conn.close()


async def test_replies_do_not_claim_sanctions_and_commands_obey_peer_scope(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        install_router(path, workers)
        await workers.operations.put(7, "sanction", peer_id=PEER, method="messages.delete",
                                     params={"peer_id": PEER, "cmids": [5]}, deadline=145)
        wrong = await ingest(workers, message(native_peer_id=PEER + 1, text="/ping"), "bad-peer")
        await workers.handle(wrong)
        assert await workers.store.resolve_chat(PEER + 1) is None
        await workers.handle(await ingest(workers, message(text="/ping"), "known"))
        _, payload = await send_one(workers, 822)
        assert payload["message"] == "🟢 Я на связи." and payload["peer_id"] == PEER
        assert (await workers.operations.get(7, "sanction")).status is OperationStatus.QUEUED


@pytest.mark.parametrize("name,grant,outcome", [
    ("kick", True, "ok"), ("mute", True, "local"), ("mute", False, "denied"),
    ("ban", False, "denied"), ("ban", True, "ok"), ("ban", True, "unknown"),
    ("ban", True, "rebound"), ("ban", True, "rejoined"), ("ban", True, "revoked"),
    ("ban", True, "join_mismatch"), ("ban", True, "rights_lost"),
    ("ban", True, "default"),
])
async def test_manual_sanction_uses_same_peer_reply_and_one_fence(tmp_path, name, grant, outcome):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await workers.store.update_chat(chat, ban_duration=180)
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (1, 17, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id = 1 WHERE chat_id = ?", (chat.chat_id,))
            await conn.commit()
        finally:
            await conn.close()
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.operations = SQLiteOperations(
            path, clock=workers.clock, on_terminal=update_sanction_audit,
        )
        executor = SanctionExecutor(
            workers.client, workers.store, workers.operations, directory=directory,
            clock=workers.clock, capabilities=lambda ref: EffectCapabilities(
                delete_for_all=grant and ref == chat, kick=grant and ref == chat,
                full_message_stream=grant and ref == chat,
                verified_join_stream=grant and ref == chat,
            ),
        )
        workers.handler = Router(
            workers.store, directory, Moderator(workers.store, directory=directory),
            PortalStore(path, bot_id=7), ButtonRegistry(bot_id=7),
            records=ModerationRecords(path, clock=workers.clock),
            manual_sanctions=ManualSanctions(path, directory, executor, clock=workers.clock),
        )
        members = {"count": 3, "items": [
            {"member_id": 15, "is_admin": False, "is_owner": False, "can_kick": True},
            {"member_id": 17, "is_admin": True}, {"member_id": -7, "is_admin": True},
        ]}
        workers.client.answer = members
        explicit = name in {"mute", "ban"} and outcome != "default"
        text = f"/{name}" + (" 2m fixture" if explicit else " fixture")
        claim = await ingest(workers, message(native_author_id=17, cmid=6, text=text,
                                              reply=Quote(15, "original", PEER, 5)))
        await workers.handle(claim)
        await workers.handle(claim)
        workers.client.answer = members
        if not grant:
            _, response = await send_one(workers, 123)
            assert response["message"] == commands.EFFECT_DISABLED
            assert not await workers.store.recent_events(chat)
        else:
            event, = await workers.store.recent_events(chat)
            assert event.user_id == 15
            if name == "mute":
                _, response = await send_one(workers, 123)
                assert " fixture" in response["message"]
                mute, = await workers.store.active_punishments(
                    chat, UserRef("vk", 15), kinds=("mute",), now=100,
                )
                assert mute.until == 220
                assert await ModerationRecords(path, clock=workers.clock).has_emulated_mute(
                    chat, 1, 15,
                )
                assert event.action == "manual:mute"
            else:
                assert event.action == f"manual:{name}_pending"
                operation = await workers.operations.claim(7, ttl_seconds=1)
                assert operation.operation.method == "messages.removeChatUser"
                workers.sanctions = executor
                if name == "ban":
                    subject = UserRef("vk", 15)
                    assert not await workers.store.active_punishments(chat, subject, now=100)
                    fallback = workers.client.call
                    writes = []

                    async def call(method, params):
                        if method == "messages.getByConversationMessageId":
                            assert params == {"peer_id": PEER, "conversation_message_ids": [8]}
                            return {"count": 1, "items": [{
                                "peer_id": PEER, "conversation_message_id": 8, "date": 104,
                                "action": {"type": "chat_invite_user",
                                           "member_id": 16 if outcome == "join_mismatch" else 15},
                            }]}
                        if method != "messages.removeChatUser":
                            return await fallback(method, params)
                        writes.append(params)
                        if outcome == "rebound":
                            async with aiosqlite.connect(path) as db:
                                await db.execute("UPDATE chats SET org_id = NULL WHERE chat_id = ?",
                                                 (chat.chat_id,))
                                await db.commit()
                        return None if outcome == "unknown" else 1

                    workers.client.call = call
                    if outcome == "rights_lost":
                        workers.client.answer["items"][2]["is_admin"] = False
                    await executor.dispatch_claim(operation)
                    expected = {"unknown": "manual:ban_unknown", "rebound": "manual:ban_kick_only",
                                "rights_lost": "manual:ban_failed"}
                    async with aiosqlite.connect(path) as db:
                        audit = await db.execute_fetchall("SELECT action FROM events WHERE id = ?",
                                                          (event.id,))
                    assert audit == [(expected.get(outcome, "manual:ban"),)]
                    if outcome == "rebound":
                        assert await workers.store.get_event(chat, event.id) is None
                    bans = await workers.store.active_punishments(chat, subject, now=100)
                    until = 220 if explicit else None
                    assert [ban.until for ban in bans] == ([] if outcome in expected else [until])
                    if outcome in {"rejoined", "revoked", "join_mismatch"}:
                        workers.clock.now = 104
                        join = MemberChange(
                            bot_id=7, native_peer_id=PEER, native_author_id=17, member_id=15,
                            action="chat_invite_user", cmid=8, occurred_at=104,
                        )
                        await workers.handle(await ingest(workers, join, "verified-rejoin"))
                        pending = await workers.operations.claim(
                            7, ttl_seconds=2, method="messages.removeChatUser",
                        )
                        assert (pending is None) == (outcome == "join_mismatch")
                        if pending is not None and outcome == "revoked":
                            async with aiosqlite.connect(path) as db:
                                await db.execute("UPDATE punishments SET revoked_at=104")
                                await db.commit()
                        if pending is not None:
                            await executor.dispatch_claim(pending)
                    wire = {"chat_id": PEER - CHAT_BASE, "member_id": 15}
                    kick_count = int(outcome != "rights_lost") + int(outcome == "rejoined")
                    assert writes == [wire] * kick_count
                    if outcome != "rebound":
                        _, response = await send_one(workers, 123)
                        if outcome == "unknown":
                            assert "не подтвердил результат" in response["message"]
                        elif outcome != "rights_lost":
                            assert "заблокирован" in response["message"]
                            assert "fixture" in response["message"]
                else:
                    fallback = workers.client.call

                    async def kick(method, params):
                        if method == "messages.removeChatUser":
                            assert params == {"chat_id": PEER - CHAT_BASE, "member_id": 15}
                            return 1
                        return await fallback(method, params)

                    workers.client.call = kick
                    await executor.dispatch_claim(operation)
                    _, response = await send_one(workers, 123)
                    assert "исключён" in response["message"] and "fixture" in response["message"]
        assert await workers.operations.claim(7, ttl_seconds=1) is None


@pytest.mark.parametrize("action,separate_log", [
    ("keep", False), ("warn", True), ("whitelist", True),
    ("delete", False), ("delete", True), ("kick", True), ("mute", True), ("ban", True),
])
async def test_review_uses_source_role_and_settles_only_once(tmp_path, action, separate_log):
    dest_peer = PEER + separate_log
    case = {"keep": 0, "warn": 1, "whitelist": 2, "delete": 3, "kick": 4, "mute": 4,
            "ban": 6}[action]
    native = action in {"delete", "kick", "ban"}
    policy = RuntimePolicy(frozenset({PEER, dest_peer}), True, True)
    async with runtime(tmp_path, policy=policy) as (path, workers):
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.operations = SQLiteOperations(
            path, clock=workers.clock, on_terminal=update_sanction_audit,
        )

        def executor():
            return SanctionExecutor(
                workers.client, workers.store, workers.operations, directory=directory,
                clock=workers.clock, capabilities=lambda ref: EffectCapabilities(
                    delete_for_all=(native or action == "mute") and ref.native_peer_id == PEER,
                    kick=native and ref.native_peer_id == PEER,
                    full_message_stream=action in {"mute", "ban"} and ref.native_peer_id == PEER,
                    verified_join_stream=action == "ban" and ref.native_peer_id == PEER,
                ),
            )

        records = ModerationRecords(path, clock=workers.clock)
        reviews = Reviews(workers.store, directory, ReviewRecords(path, clock=workers.clock),
                          peers=workers.policy.peers, executor=executor())
        workers.handler = Router(
            workers.store, directory, Moderator(workers.store, directory=directory, records=records,
                                                clock=workers.clock),
            PortalStore(path, bot_id=7, clock=workers.clock), reviews.buttons,
            records=records, reviews=reviews,
        )
        source = await workers.store.allocate_chat(PEER, "conversation")
        destination = await workers.store.allocate_chat(dest_peer, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (1, 17, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id = 1 WHERE platform = 'vk'")
            await conn.commit()
        finally:
            await conn.close()
        if separate_log:
            assert await workers.store.set_log_chat(source, destination)
        await workers.store.update_chat(source, mode="review", first_message_action="review")
        source_admin = False
        provider_call = workers.client.call
        writes = []
        sanction_stop = asyncio.Event()

        async def call(method, params):
            if method == "messages.getConversationMembers":
                admin = source_admin if params["peer_id"] == PEER else True
                return {"count": 3, "items": [
                    {"member_id": 15, "is_admin": False, "is_owner": False, "can_kick": True},
                    {"member_id": 17, "is_admin": admin, "is_owner": False},
                    {"member_id": -7, "is_admin": True, "is_owner": False},
                ]}
            if method == "messages.getByConversationMessageId":
                assert params == {"peer_id": PEER, "conversation_message_ids": [5]}
                return {"count": 1, "items": [{
                    "peer_id": PEER, "conversation_message_id": 5, "from_id": 15,
                }]}
            if method in {"messages.delete", "messages.removeChatUser"}:
                writes.append((method, params))
                sanction_stop.set()
                return [{"conversation_message_id": 5, "response": 1}] if action == "delete" else 1
            return await provider_call(method, params)

        workers.client.call = call
        caps = ClientCapabilities(True, True, ("callback",))
        await workers.handle(await ingest(workers, message(capabilities=caps), "incident"))
        incident, = await workers.store.recent_events(source)
        assert incident.action == "review"
        _, prompt = await send_one(workers, [{
            "peer_id": dest_peer, "message_id": 900, "conversation_message_id": 20,
        }])
        assert prompt["peer_ids"] == [dest_peer]
        assert "⚠️ На проверку:" in prompt["message"]
        assert f"/case {incident.id}" in prompt["message"]

        def click(key):
            if separate_log:
                return message(native_peer_id=dest_peer, native_author_id=17, cmid=21,
                               text=str(case + 1), reply=Quote(-7, "notice", dest_peer, 20))
            buttons = json.loads(prompt["keyboard"])["buttons"]
            button = [button for row in buttons for button in row][case]["action"]
            return ButtonPress(bot_id=7, native_peer_id=PEER, native_author_id=17, cmid=20,
                               event_id=key, payload_json=button["payload"])

        workers.client.answer = 1
        await workers.handle(await ingest(workers, click("denied"), "denied"))
        assert (await workers.store.get_event(source, incident.id)).action == "review"
        source_admin = True
        await workers.handle(await ingest(workers, click("allowed"), "allowed"))
        await workers.handle(await ingest(workers, click("replayed"), "replayed"))
        pending = "_pending" if native else ""
        stored = await workers.store.get_event(source, incident.id)
        assert stored.action == f"manual:{action}{pending}"
        assert await workers.store.count_warnings(source, UserRef("vk", 15), now=100) == (
            action == "warn"
        )
        assert await workers.store.is_whitelisted(source, UserRef("vk", 15)) == (
            action == "whitelist"
        )
        _, confirmation = await send_one(workers, 901)
        assert confirmation["peer_id"] == dest_peer
        if action == "mute":
            assert await records.has_emulated_mute(source, 1, 15)
            assert "права VK не изменены" in confirmation["message"]
        if native:
            assert "ещё не подтверждён" in confirmation["message"]
            assert not await workers.store.active_punishments(
                source, UserRef("vk", 15), kinds=("ban",), now=100,
            )
            workers.sanctions = executor()
            await asyncio.wait_for(workers.dispatch_sanctions(sanction_stop), timeout=1)
            assert writes == ([
                ("messages.delete", {"peer_id": PEER, "cmids": [5], "delete_for_all": 1}),
            ] if action == "delete" else [
                ("messages.removeChatUser", {"chat_id": PEER - CHAT_BASE, "member_id": 15}),
            ])
            assert (await workers.store.get_event(source, incident.id)).action == f"manual:{action}"
            assert bool(await workers.store.active_punishments(
                source, UserRef("vk", 15), kinds=("ban",), now=100,
            )) == (action == "ban")
        assert await workers.operations.claim(7, ttl_seconds=1) is None


@pytest.mark.parametrize("recoverable", [True, False])
async def test_case_reissues_only_open_review_after_runner_restart(tmp_path, recoverable):
    async with runtime(tmp_path) as (path, workers):
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        records = ModerationRecords(path, clock=workers.clock)

        def install():
            reviews = Reviews(workers.store, directory, ReviewRecords(path, clock=workers.clock),
                              peers=workers.policy.peers)
            workers.handler = Router(
                workers.store, directory, Moderator(workers.store, directory=directory),
                PortalStore(path, bot_id=7, clock=workers.clock), reviews.buttons,
                records=records, reviews=reviews,
            )
            return reviews

        source = await workers.store.allocate_chat(PEER, "conversation")
        conn = await connect(path)
        try:
            await conn.execute("INSERT INTO portal_orgs VALUES (1, 17, 'org', 100, 'vk')")
            await conn.execute("UPDATE chats SET org_id = 1 WHERE chat_id = ?", (source.chat_id,))
            await conn.commit()
        finally:
            await conn.close()

        provider_call = workers.client.call

        async def call(method, params):
            if method == "messages.getConversationMembers":
                return {"count": 1, "items": [{"member_id": 17, "is_admin": True}]}
            return await provider_call(method, params)

        workers.client.call = call
        original = message(capabilities=ClientCapabilities(True, True, ("callback",)))
        event_id = await workers.store.add_event(
            source, user=UserRef("vk", 15), verdict="review", action="review",
            now=100 if recoverable else 100 - 86400,
        )
        old = install()
        notice = await old.notice(original, source, event_id)
        old_handle = None
        if notice is not None:
            assert notice.menu.bind(20)
            old_handle = json.loads(notice.menu.keyboard)["buttons"][0][0]["action"]["payload"]
        new = install()
        if old_handle:
            old_press = ButtonPress(bot_id=7, native_peer_id=PEER, native_author_id=17, cmid=20,
                                    event_id="old-click", payload_json=old_handle)
            assert await new.buttons.resolve(old_press) is None

        request = replace(original, native_author_id=17, cmid=21, text=f"/case #{event_id}")
        await workers.handle(await ingest(workers, request, "recover"))
        if recoverable:
            _, prompt = await send_one(workers, [{
                "peer_id": PEER, "message_id": 900, "conversation_message_id": 22,
            }])
            action = json.loads(prompt["keyboard"])["buttons"][0][0]["action"]
            assert action["payload"] != old_handle
            press = ButtonPress(bot_id=7, native_peer_id=PEER, native_author_id=17, cmid=22,
                                event_id="new-click", payload_json=action["payload"])
            workers.client.answer = 1
            await workers.handle(await ingest(workers, press, "settle"))
        else:
            _, card = await send_one(workers, 950)
            assert "keyboard" not in card
            assert await workers.operations.claim(7, ttl_seconds=1) is None
        current = await workers.store.get_event(source, event_id)
        assert current.action == ("manual:keep" if recoverable else "review")
