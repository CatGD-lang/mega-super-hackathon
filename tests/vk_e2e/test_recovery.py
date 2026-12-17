"""Stage 5 fault acceptance with the production VK runtime and disposable WAL databases."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import defaultdict, deque
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.db.database import connect, init_db
from app.db.vk_storage.ingress import SQLiteInbox
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.db.vk_storage.scoped import ScopedStore
from app.vk import runner
from app.vk.config import VKConfig
from app.vk.domain.delivery import ReplyQueue
from app.vk.domain.feed import FeedCapture
from app.vk.transport.capabilities import REQUIRED_EVENTS
from app.vk.transport.client import API_VERSION, VkClient
from app.vk.transport.events import CHAT_BASE, MAX_UPDATES
from app.vk.transport.inbox import GapReason, PollCursor, PollGap
from app.vk.transport.long_poll import LongPoll, PollOutcome

GROUP, OTHER_GROUP = 7, 8
PEER, OTHER_PEER, THIRD_PEER = CHAT_BASE + 12, CHAT_BASE + 13, CHAT_BASE + 14
ORG, OTHER_ORG = 31, 32
ACTOR, TARGET = 17, 15
NOW = 1_800_000_000
KICK = "messages.removeChatUser"


class Clock:
    now = NOW

    def __call__(self):
        return self.now


def message(group, peer, cmid, text="fixture", *, author=ACTOR):
    return {"group_id": group, "type": "message_new", "object": {"message": {
        "peer_id": peer, "from_id": author, "conversation_message_id": cmid,
        "date": NOW, "text": text,
    }}}


def batch(ts, *updates):
    return {"ts": str(ts), "updates": updates}


class FakeVkHttp:
    """Fake only the HTTP boundary; use VkClient and LongPoll for the wire contract."""

    def __init__(self):
        self.batches = defaultdict(deque)
        self.checks = []
        self.mutations = []
        self.pending = asyncio.Event()
        self.on_kick = None

    def session(self, **_):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def close(self):
        pass

    @staticmethod
    async def _chunks(value, _size):
        yield json.dumps(value).encode()

    @asynccontextmanager
    async def _reply(self, value):
        yield SimpleNamespace(
            status=200, headers={}, content_length=None,
            content=SimpleNamespace(iter_chunked=lambda size: self._chunks(value, size)),
        )

    @asynccontextmanager
    async def get(self, url, *, params, allow_redirects):
        group = int(url.path[1:])
        assert url.host == "lp.invalid"
        assert not allow_redirects
        assert params == {"act": "a_check", "key": f"fixture-key-{group}",
                          "ts": params["ts"], "wait": "25"}
        self.checks.append((group, params["ts"]))
        if self.batches[group]:
            value = self.batches[group].popleft()
            if callable(value):
                value = await value()
        else:
            # An idle provider remains in a_check until the runner shuts down.
            await self.pending.wait()
            pytest.fail("idle poll unexpectedly released")
        async with self._reply(value) as reply:
            yield reply

    @asynccontextmanager
    async def post(self, url, *, data, headers, **options):
        assert url.startswith("https://api.vk.ru/method/")
        assert data["v"] == API_VERSION and options["allow_redirects"] is False
        group = int(headers["Authorization"].removeprefix("Bearer fixture-token-"))
        method = url.rsplit("/", 1)[1]
        if method == "groups.getLongPollSettings":
            assert data["group_id"] == str(group)
            value = {"is_enabled": 1, "api_version": API_VERSION,
                     "events": dict.fromkeys(REQUIRED_EVENTS, 1)}
        elif method == "groups.getLongPollServer":
            assert data["group_id"] == str(group)
            value = {"server": f"https://lp.invalid/{group}",
                     "key": f"fixture-key-{group}", "ts": "10"}
        elif method == "messages.getConversationMembers":
            assert int(data["peer_id"]) in {PEER, OTHER_PEER, THIRD_PEER}
            value = {"count": 3, "items": [
                {"member_id": -group, "is_admin": True},
                {"member_id": ACTOR, "is_admin": True},
                {"member_id": TARGET, "is_admin": False, "is_owner": False, "can_kick": True},
            ]}
        elif method == "users.get":
            assert data["from_group_id"] == str(group)
            value = []
        elif method in {KICK, "messages.send"}:
            self.mutations.append((group, method, dict(data)))
            if method == KICK and self.on_kick is not None:
                await self.on_kick()
            value = ([{"peer_id": int(data["peer_ids"]), "message_id": 0,
                       "conversation_message_id": 99}]
                     if method == "messages.send" and "peer_ids" in data else 1)
        else:
            pytest.fail(f"unexpected fake VK method: {method}")
        async with self._reply({"response": value}) as reply:
            yield reply

    @property
    def kicks(self):
        return [(group, {k: v for k, v in data.items() if k != "v"})
                for group, method, data in self.mutations if method == KICK]


@pytest.fixture
def vk_http(monkeypatch):
    fake = FakeVkHttp()
    monkeypatch.setattr(runner.aiohttp, "ClientSession", fake.session)
    return fake


@asynccontextmanager
async def database(path):
    db = await connect(path)
    try:
        yield db
    finally:
        await db.close()


@pytest_asyncio.fixture
async def path(tmp_path):
    path = tmp_path / "acceptance.db"
    async with database(path) as db:
        await init_db(db)
        await db.executemany(
            "INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id, owner_platform) "
            "VALUES (?, ?, ?, ?, 'vk')",
            [(org, f"Fixture {org}", NOW, ACTOR) for org in (ORG, OTHER_ORG)],
        )
        await db.commit()
    return path


async def rows(path, sql, params=()):
    async with database(path) as db:
        return [tuple(row) for row in await db.execute_fetchall(sql, params)]


async def execute(path, sql, params=()):
    async with database(path) as db:
        await db.execute(sql, params)
        await db.commit()


async def bind(path, group, peer, org):
    store = await ScopedStore.open(path, bot_id=group)
    try:
        chat = await store.allocate_chat(peer, "conversation")
    finally:
        await store.close()
    await execute(path, "UPDATE chats SET org_id=? WHERE chat_id=?", (org, chat.chat_id))
    await execute(path, "INSERT INTO message_feed_groups(chat_id, platform) VALUES (?, 'vk')",
                  (chat.chat_id,))
    return chat


def config(path, group):
    return VKConfig(enabled=True, group_id=group, token=f"fixture-token-{group}",
                    database_path=path)


@pytest.fixture
def runtime_clock(monkeypatch):
    clock = Clock()

    def with_clock(cls):
        def make(*args, **kwargs):
            return cls(*args, **kwargs, clock=clock)
        return make

    for cls in (SQLiteInbox, SQLiteOperations, ReplyQueue, FeedCapture, runner.Workers,
                runner.ManualSanctions, runner.Directory, runner.SanctionExecutor):
        monkeypatch.setattr(runner, cls.__name__, with_clock(cls))
    return clock


@asynccontextmanager
async def running_vk(path, chat, *, expect_crash=False):
    stop = asyncio.Event()
    policy = runner.RuntimePolicy.from_env({
        "SHIELD_VK_CONVERSATION_PEERS": str(chat.native_peer_id),
        "SHIELD_VK_COMMANDS": "true",
        "SHIELD_VK_MODERATION_GRANTS": f"{chat.native_peer_id}:{ORG}:kick+join_stream",
    })
    task = asyncio.create_task(runner.run_vk(
        config(path, chat.bot_id), policy, stop,
    ))
    try:
        yield task
    except BaseException:
        stop.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 12)
        raise
    else:
        stop.set()
        if expect_crash:
            assert task.done()  # The caller awaited and checked the injected failure.
        else:
            assert await asyncio.wait_for(task, 12) == 0


async def wait_for_rows(task, path, sql, expected):
    async with asyncio.timeout(12):
        while True:
            if task.done():
                task.result()
                pytest.fail("VK stopped before reaching the expected durable state")
            if await rows(path, sql) == expected:
                return
            await asyncio.sleep(0.01)


def command_batch(ts):
    return batch(ts, message(GROUP, PEER, 5, f"/ban [id{TARGET}|Fixture user] 2m"))


def exact_kick():
    return (GROUP, {"chat_id": str(PEER - CHAT_BASE), "member_id": str(TARGET)})


class InjectedCrash(RuntimeError):
    pass


KICK_STATE = ("SELECT group_id, peer_id, status, attempts FROM vk_operations "
              "WHERE method='messages.removeChatUser' ORDER BY group_id")
AUDIT = "SELECT bot_id, org_id, user_id, action FROM events WHERE action LIKE 'manual:ban%'"
BANS = 'SELECT org_id, chat_id, user_id, kind, effect, "until" FROM punishments'


@pytest.mark.parametrize("boundary", ["before_dispatch", "after_ack", "terminal_rollback"])
async def test_vk_runner_crash_recovers_only_unstarted_intent(
    path, tmp_path, vk_http, runtime_clock, monkeypatch, boundary,
):
    clock = runtime_clock
    chat = await bind(path, GROUP, PEER, ORG)
    other_chat = await bind(path, OTHER_GROUP, PEER, OTHER_ORG)
    assert chat.chat_id != other_chat.chat_id
    vk_http.batches[GROUP].append(command_batch(11))
    checkpoint, crash = asyncio.Event(), asyncio.Event()
    original_claim = None

    async def interrupt(claim):
        nonlocal original_claim
        original_claim = claim
        checkpoint.set()
        await crash.wait()
        if boundary != "terminal_rollback":
            raise InjectedCrash(boundary)

    if boundary == "before_dispatch":
        begin = SQLiteOperations.begin_dispatch

        async def at_begin(self, claim, **kwargs):
            if claim.operation.method == KICK:
                await interrupt(claim)
            return await begin(self, claim, **kwargs)

        monkeypatch.setattr(SQLiteOperations, "begin_dispatch", at_begin)
    else:
        finish = SQLiteOperations.finish

        async def at_finish(self, claim, **kwargs):
            if claim.operation.method == KICK:
                assert kwargs["outcome"] is OperationStatus.SUCCEEDED
                await interrupt(claim)
            return await finish(self, claim, **kwargs)

        monkeypatch.setattr(SQLiteOperations, "finish", at_finish)

    before = boundary == "before_dispatch"
    if boundary == "terminal_rollback":
        await execute(path, """CREATE TRIGGER acceptance_fail_terminal AFTER INSERT ON punishments
            BEGIN SELECT RAISE(ABORT, 'acceptance terminal rollback'); END""")
    journal = SQLiteOperations(path, clock=clock)
    async with running_vk(path, chat, expect_crash=True) as task:
        try:
            await asyncio.wait_for(checkpoint.wait(), 12)
            assert await rows(path, KICK_STATE) == [
                (GROUP, PEER, "claimed" if before else "running", int(not before)),
            ]
            assert await rows(path, AUDIT) == [(GROUP, ORG, TARGET, "manual:ban_pending")]
            assert await rows(path, BANS) == []
            assert await rows(path, "SELECT group_id, peer_id, status FROM vk_inbox") == [
                (GROUP, PEER, "done"),
            ]
            assert vk_http.kicks == ([] if before else [exact_kick()])

            # Compete on independent SQLite connections while the real worker holds its claim.
            assert await asyncio.gather(*(
                SQLiteOperations(path, clock=clock).claim(GROUP, ttl_seconds=4, method=KICK)
                for _ in range(3)
            )) == [None] * 3
            (key,), = await rows(path, "SELECT operation_key FROM vk_operations WHERE method=?",
                                 (KICK,))
            await journal.put(
                OTHER_GROUP, key, peer_id=PEER, method=KICK,
                params={"chat_id": PEER - CHAT_BASE, "member_id": TARGET}, deadline=NOW + 90,
            )
        finally:
            crash.set()
        error = sqlite3.IntegrityError if boundary == "terminal_rollback" else InjectedCrash
        match = "acceptance terminal rollback" if boundary == "terminal_rollback" else boundary
        with pytest.raises(error, match=match):
            await asyncio.wait_for(task, 12)

    assert await rows(path, KICK_STATE) == [
        (GROUP, PEER, "claimed" if before else "running", int(not before)),
        (OTHER_GROUP, PEER, "queued", 0),
    ]
    assert await rows(path, AUDIT) == [(GROUP, ORG, TARGET, "manual:ban_pending")]
    assert await rows(path, BANS) == []
    if before:
        monkeypatch.setattr(SQLiteOperations, "begin_dispatch", begin)
    else:
        monkeypatch.setattr(SQLiteOperations, "finish", finish)
    if boundary == "terminal_rollback":
        await execute(path, "DROP TRIGGER acceptance_fail_terminal")

    # Restore a SQLite online backup into a new file in the pre-dispatch case. Never
    # restart the source and restore simultaneously against a shared provider scope.
    recovery_path = path
    if before:
        recovery_path = tmp_path / "restored.db"
        async with database(path) as source, database(recovery_path) as restored:
            await source.backup(restored)
            assert await init_db(restored) == []
        assert await rows(recovery_path, "PRAGMA integrity_check") == [("ok",)]
        assert await rows(recovery_path, "PRAGMA foreign_key_check") == []
        assert await rows(recovery_path, KICK_STATE) == await rows(path, KICK_STATE)
        assert await rows(recovery_path, AUDIT) == await rows(path, AUDIT)

    clock.now += 46  # Expire the original claim but not the command/intent deadline.
    recovered = SQLiteOperations(recovery_path, clock=clock)
    assert not await recovered.release_claim(original_claim)
    assert await recovered.begin_dispatch(original_claim) is None
    assert not await recovered.finish(original_claim, outcome=OperationStatus.SUCCEEDED)
    vk_http.batches[GROUP].append(command_batch(12))  # Replay exact delivery on restart.
    async with running_vk(recovery_path, chat) as task:
        await wait_for_rows(task, recovery_path, KICK_STATE, [
            (GROUP, PEER, "succeeded" if before else "unknown", 1),
            (OTHER_GROUP, PEER, "queued", 0),
        ])
        await wait_for_rows(task, recovery_path,
                            "SELECT ts FROM vk_poll_cursor WHERE group_id=7", [("12",)])
        await wait_for_rows(task, recovery_path, "SELECT group_id, peer_id, status, attempts "
                            "FROM vk_operations WHERE method='messages.send'",
                            [(GROUP, PEER, "succeeded", 1)])
        await wait_for_rows(task, recovery_path,
                            "SELECT message_id, user_id FROM message_feed ORDER BY message_id",
                            [(5, ACTOR), (99, -GROUP)])
    assert (GROUP, "11") in vk_http.checks  # Resume durable ts, not discovery's initial ts=10.
    assert vk_http.kicks == [exact_kick()]
    (send_group, body), = [(group, body) for group, method, body in vk_http.mutations
                           if method == "messages.send"]
    assert send_group == GROUP and body["peer_ids"] == str(PEER)
    if before:
        assert "заблокирован" in body["message"] and "Блокировка локальная" in body["message"]
    else:
        assert "не подтвердил результат" in body["message"]
    assert await rows(recovery_path, "SELECT random_id FROM vk_operations WHERE method=?",
                      ("messages.send",)) == [(int(body["random_id"]),)]
    assert await rows(recovery_path, AUDIT) == [
        (GROUP, ORG, TARGET, "manual:ban" if before else "manual:ban_unknown"),
    ]
    assert await rows(recovery_path, BANS) == (
        [(ORG, chat.chat_id, TARGET, "ban", "emulated", NOW + 120)] if before else []
    )
    assert await rows(recovery_path, "SELECT group_id, peer_id, status FROM vk_inbox") == [
        (GROUP, PEER, "done"),
    ]
    assert await rows(recovery_path, "SELECT org_id, chat_id, message_id FROM message_feed "
                      "ORDER BY message_id") == [
        (ORG, chat.chat_id, 5), (ORG, chat.chat_id, 99),
    ]
    if before:
        assert await rows(path, KICK_STATE) == [(GROUP, PEER, "claimed", 0),
                                                (OTHER_GROUP, PEER, "queued", 0)]
        assert await rows(path, BANS) == []


@pytest.mark.parametrize("fault", ["move_before", "move_after", "gap_before"])
async def test_vk_runner_rechecks_durable_scope_and_stream_at_db_boundaries(
    path, vk_http, runtime_clock, monkeypatch, fault,
):
    chat = await bind(path, GROUP, PEER, ORG)
    vk_http.batches[GROUP].append(command_batch(11))
    allow_gap = asyncio.Event()
    gap_sql = "SELECT ts, gap_reason, gap_from_ts FROM vk_poll_cursor WHERE group_id=7"
    gap_row = [("15", "history_expired", "11")]

    async def report_gap():
        await allow_gap.wait()
        return {"failed": 1, "ts": "15"}

    if fault == "gap_before":
        vk_http.batches[GROUP].append(report_gap)

    async def move_chat():
        # A separate writer can commit at either boundary; VK is not called under a DB lock.
        await execute(path, "UPDATE chats SET org_id=? WHERE chat_id=?", (OTHER_ORG, chat.chat_id))

    before = fault != "move_after"
    if before:
        begin = SQLiteOperations.begin_dispatch

        async def at_begin(self, claim, **kwargs):
            if claim.operation.method == KICK:
                # The caller already passed preflight. Invalidate the authorization just
                # before its transactional check, using a distinct writer.
                if fault == "move_before":
                    await move_chat()
                else:
                    allow_gap.set()
                    async with asyncio.timeout(5):
                        while await rows(path, gap_sql) != gap_row:
                            await asyncio.sleep(0.01)
            return await begin(self, claim, **kwargs)

        monkeypatch.setattr(SQLiteOperations, "begin_dispatch", at_begin)
    else:
        vk_http.on_kick = move_chat

    async with running_vk(path, chat) as task:
        await wait_for_rows(task, path, KICK_STATE, [
            (GROUP, PEER, "failed" if before else "succeeded", int(not before)),
        ])
    assert vk_http.kicks == ([] if before else [exact_kick()])
    assert await rows(path, AUDIT) == [
        (GROUP, ORG, TARGET, "manual:ban_failed" if before else "manual:ban_kick_only"),
    ]
    # A provider-confirmed kick in the second case is not a confirmed local ban.
    assert await rows(path, BANS) == []
    org = ORG if fault == "gap_before" else OTHER_ORG
    assert await rows(path, "SELECT org_id FROM chats WHERE chat_id=?", (chat.chat_id,)) == [(org,)]
    if fault == "gap_before":
        assert await rows(path, gap_sql) == gap_row


async def feed_workers(stack, path, group, peers, inbox, http, clock):
    store = await ScopedStore.open(path, bot_id=group)
    stack.push_async_callback(store.close)
    return runner.Workers(
        store=store, inbox=inbox, operations=SQLiteOperations(path, clock=clock),
        replies=ReplyQueue(path, clock=clock),
        feed=FeedCapture(path, bot_id=group, peers=frozenset(peers), clock=clock),
        client=VkClient(http, config(path, group).token),
        policy=runner.RuntimePolicy(peers=frozenset(peers)), clock=clock,
    )


async def test_vk_saturated_inbox_drains_by_peer_and_fences_old_poll_across_gap(path, vk_http):
    clock = Clock()
    group_inbox = SQLiteInbox(path, capacity=MAX_UPDATES, max_active_peers=2, clock=clock)
    other_inbox = SQLiteInbox(path, capacity=MAX_UPDATES, max_active_peers=2, clock=clock)
    group_lease, other_lease = await asyncio.gather(
        group_inbox.acquire(GROUP, ttl_seconds=20),
        other_inbox.acquire(OTHER_GROUP, ttl_seconds=90),
    )
    peers = (PEER, OTHER_PEER, THIRD_PEER)
    for peer in peers:
        await bind(path, GROUP, peer, ORG)
    await bind(path, OTHER_GROUP, PEER, OTHER_ORG)
    backlog = [message(GROUP, peer, cmid) for cmid in range(1, MAX_UPDATES // 3 + 2)
               for peer in peers][:MAX_UPDATES - 1]
    late_entered, release_late = asyncio.Event(), asyncio.Event()

    async def stale_response():
        late_entered.set()
        await release_late.wait()
        return batch(999, message(GROUP, PEER, MAX_UPDATES + 1, "stale leader"))

    vk_http.batches[GROUP].extend([
        batch(11, *backlog),
        batch(12, backlog[0], message(GROUP, PEER, MAX_UPDATES),
              message(GROUP, OTHER_PEER, MAX_UPDATES)),
        stale_response,
        {"failed": 1, "ts": "15"},
        batch(16, backlog[0]),  # Stable dedup survives the gap and the epoch rollover.
    ])
    vk_http.batches[OTHER_GROUP].append(batch(21, message(OTHER_GROUP, PEER, 1)))
    async with AsyncExitStack() as stack:
        group_workers = await feed_workers(stack, path, GROUP, peers, group_inbox, vk_http, clock)
        other_workers = await feed_workers(stack, path, OTHER_GROUP, (PEER,), other_inbox,
                                           vk_http, clock)
        poll = await stack.enter_async_context(LongPoll(group_workers.client, group_inbox,
                                                       group_lease))
        other_poll = await stack.enter_async_context(LongPoll(other_workers.client, other_inbox,
                                                             other_lease))
        assert await asyncio.gather(poll.step(), other_poll.step()) == [PollOutcome.INITIALIZED] * 2
        assert await poll.step() is PollOutcome.ACCEPTED
        saved = (await group_inbox.poll_state(group_lease)).cursor
        assert saved == PollCursor("11", revision=2)

        # Two new rows cannot fit in one free slot. Keep the whole batch and cursor intact.
        assert await poll.step() is PollOutcome.BACKPRESSURE
        assert await poll.step() is PollOutcome.BACKPRESSURE
        assert (await group_inbox.poll_state(group_lease)).cursor == saved
        assert vk_http.checks == [(GROUP, "10"), (GROUP, "11")]
        assert await rows(
            path, "SELECT group_id, retained_count FROM vk_poll_cursor ORDER BY 1",
        ) == [
            (GROUP, MAX_UPDATES - 1), (OTHER_GROUP, 0),
        ]
        assert await rows(path, "SELECT max(ingest_seq), count(*) FROM vk_inbox") == [
            (MAX_UPDATES - 1, MAX_UPDATES - 1),
        ]

        # Drive real runner handling while admission for the busy group is paused.
        assert await other_poll.step() is PollOutcome.ACCEPTED
        other = await other_inbox.claim(OTHER_GROUP, ttl_seconds=45, peer_id=PEER)
        await other_workers.handle(other)
        heads = await asyncio.gather(
            group_inbox.claim(GROUP, ttl_seconds=5), other_inbox.claim(GROUP, ttl_seconds=5),
        )
        assert sorted((h.peer_id, h.event.cmid, h.ingest_seq) for h in heads) == [
            (PEER, 1, 1), (OTHER_PEER, 1, 2),
        ]
        assert await group_inbox.claim(GROUP, ttl_seconds=5, peer_id=PEER) is None
        assert await group_inbox.claim(GROUP, ttl_seconds=5, peer_id=THIRD_PEER) is None
        first, second = sorted(heads, key=lambda head: head.ingest_seq)
        await group_workers.handle(first)

        assert await poll.step() is PollOutcome.ACCEPTED
        assert (await group_inbox.poll_state(group_lease)).cursor == PollCursor("12", revision=3)
        assert vk_http.checks == [(GROUP, "10"), (GROUP, "11"), (OTHER_GROUP, "10")]
        assert await rows(path, "SELECT peer_id, ingest_seq FROM vk_inbox WHERE group_id=? "
                          "AND ingest_seq>=? ORDER BY ingest_seq", (GROUP, MAX_UPDATES)) == [
            (PEER, MAX_UPDATES), (OTHER_PEER, MAX_UPDATES + 1),
        ]
        # A completely full inbox does not issue another a_check, even without a pending batch.
        assert not (await group_inbox.poll_state(group_lease)).has_capacity
        assert await poll.step() is PollOutcome.BACKPRESSURE
        assert vk_http.checks == [(GROUP, "10"), (GROUP, "11"), (OTHER_GROUP, "10")]
        await group_workers.handle(second)

        old_head = await group_inbox.claim(GROUP, ttl_seconds=5, peer_id=PEER)
        assert old_head.event.cmid == 2
        stale = asyncio.create_task(poll.step())
        try:
            await asyncio.wait_for(late_entered.wait(), 5)
            clock.now += 20
            replacement = SQLiteInbox(path, capacity=MAX_UPDATES, max_active_peers=2, clock=clock)
            new_lease = await replacement.acquire(GROUP, ttl_seconds=90)
            assert new_lease.epoch == group_lease.epoch + 1
            assert (await replacement.poll_state(new_lease)).cursor == PollCursor("12", revision=3)
            release_late.set()
            assert await asyncio.wait_for(stale, 5) is PollOutcome.FENCED
            assert (await replacement.poll_state(new_lease)).cursor == PollCursor("12", revision=3)

            new_head = await replacement.claim(GROUP, ttl_seconds=45, peer_id=PEER)
            assert (new_head.ingest_seq, new_head.event.cmid) == (old_head.ingest_seq, 2)
            assert new_head.token != old_head.token
            await group_workers.handle(old_head)
            assert not await group_inbox.finish(old_head)
            assert await replacement.owns_claim(new_head)
            await group_workers.handle(new_head)

            async with LongPoll(group_workers.client, replacement, new_lease) as restarted:
                assert await restarted.step() is PollOutcome.GAP
                gap = PollGap(GapReason.HISTORY_EXPIRED, "12", "15", 4)
                assert (await replacement.poll_state(new_lease)).cursor == PollCursor(
                    "15", revision=4, gap=gap,
                )
                assert await restarted.step() is PollOutcome.ACCEPTED
                assert (await replacement.poll_state(new_lease)).cursor == PollCursor(
                    "16", revision=5, gap=gap,
                )
            other_state = await other_inbox.poll_state(other_lease)
            assert other_state.cursor == PollCursor("21", revision=2)
        finally:
            release_late.set()
            await asyncio.wait_for(asyncio.gather(stale, return_exceptions=True), 5)

    assert vk_http.checks == [(GROUP, "10"), (GROUP, "11"), (OTHER_GROUP, "10"),
                              (GROUP, "12"), (GROUP, "12"), (GROUP, "15")]
    assert await rows(path, "SELECT group_id, status, count(*), count(payload) FROM vk_inbox "
                      "GROUP BY group_id,status ORDER BY 1,2") == [
        (GROUP, "done", 3, 0), (GROUP, "pending", MAX_UPDATES - 2, MAX_UPDATES - 2),
        (OTHER_GROUP, "done", 1, 0),
    ]
    assert await rows(
        path, "SELECT c.bot_id, c.native_peer_id, m.org_id, m.message_id "
        "FROM message_feed m JOIN chats c USING (platform,chat_id) ORDER BY 1,2,4",
    ) == [
        (GROUP, PEER, ORG, 1), (GROUP, PEER, ORG, 2), (GROUP, OTHER_PEER, ORG, 1),
        (OTHER_GROUP, PEER, OTHER_ORG, 1),
    ]
    assert vk_http.mutations == []
