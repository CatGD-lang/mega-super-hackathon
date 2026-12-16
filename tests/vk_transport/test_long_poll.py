import asyncio
import json
from collections import deque

import aiohttp
import pytest

from app.vk.transport import long_poll
from app.vk.transport.errors import VkApiError, VkTransientError
from app.vk.transport.inbox import (
    CommitResult,
    GapReason,
    PollCommit,
    PollCursor,
    PollGap,
    PollLease,
    PollState,
)
from app.vk.transport.long_poll import (
    LongPoll,
    LongPollHttpError,
    LongPollNetworkError,
    LongPollProtocolError,
    PollOutcome,
)

SERVER = "https://lp.vk.test/poll"
KEY = "test-key"
GROUP = 42


class FakeInbox:
    """One group, store time and logical transactions; no SQLite in this stage."""

    def __init__(self):
        self.cursor = PollCursor()
        self.active = None
        self.epoch = 0
        self.now = 0
        self.deadline = 0
        self.capacity = 10
        self.inbox = {}
        self.pending = set()
        self.fail_commit = False

    async def acquire(self, group_id, *, ttl_seconds):
        assert group_id == GROUP
        if self.active is not None and self._owns(self.active):
            return None
        self.epoch += 1
        self.active = PollLease(group_id, self.epoch)
        self.deadline = self.now + ttl_seconds
        return self.active

    def _owns(self, lease):
        return self.active == lease and self.now < self.deadline

    async def renew(self, lease, *, ttl_seconds):
        if not self._owns(lease):
            return False
        self.deadline = self.now + ttl_seconds
        return True

    async def release(self, lease):
        if self._owns(lease):
            self.active = None

    async def poll_state(self, lease):
        if self._owns(lease):
            return PollState(self.cursor, len(self.pending) < self.capacity)
        return None

    async def commit(self, lease, change):
        if not self._owns(lease) or change.expected != self.cursor:
            return CommitResult.FENCED
        new = {}
        for delivery in change.deliveries:
            if delivery.delivery_key not in self.inbox:
                new.setdefault(delivery.delivery_key, delivery)
        pending = {key for key, row in new.items() if row.event is not None}
        if self.fail_commit:
            raise RuntimeError("write failed before durable commit")
        if len(pending | self.pending) > self.capacity:
            return CommitResult.FULL
        self.inbox.update(new)
        self.pending.update(pending)
        self.cursor = change.next_cursor()
        return CommitResult.COMMITTED


class FakeApi:
    def __init__(self):
        self.calls = []
        self.responses = deque([self.server()])

    @staticmethod
    def server(*, ts="10", key=KEY, url=SERVER):
        return {"server": url, "key": key, "ts": ts}

    async def call(self, method, params):
        self.calls.append((method, params))
        value = self.responses.popleft()
        if isinstance(value, BaseException):
            raise value
        return value


class Response:
    def __init__(self, value=None, *, status=200, chunks=None, content_length=None, on_enter=None):
        self.status = status
        self.headers = {}
        self.content_length = content_length
        self.content = self
        self.chunks = [json.dumps(value).encode()] if chunks is None else chunks
        self.on_enter = on_enter

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk

    async def __aenter__(self):
        if self.on_enter:
            await self.on_enter()
        return self

    async def __aexit__(self, *_):
        pass


class FakeSession:
    def __init__(self):
        self.calls = []
        self.options = {}
        self.responses = deque()
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((str(url), kwargs))
        value = self.responses.popleft()
        if isinstance(value, BaseException):
            raise value
        return value

    async def close(self):
        self.closed = True


@pytest.fixture
def http(monkeypatch):
    session = FakeSession()

    def create(**kwargs):
        session.options.update(kwargs)
        return session

    monkeypatch.setattr(long_poll.aiohttp, "ClientSession", create)
    return session


async def setup(*, cursor=None):
    db, api = FakeInbox(), FakeApi()
    if cursor:
        db.cursor = cursor
    lease = await db.acquire(GROUP, ttl_seconds=100)
    return db, api, lease


def message(cmid, *, peer=2_000_000_001):
    return {"group_id": GROUP, "type": "message_new", "object": {"message": {
        "peer_id": peer, "from_id": 7, "conversation_message_id": cmid, "date": 1, "text": "hi",
    }}}


def batch(ts, *updates):
    return Response({"ts": ts, "updates": updates})


async def test_bootstrap_success_replay_and_transport_isolation(http):
    db, api, lease = await setup()
    row1, row2 = message(3), message(3, peer=2_000_000_002)
    http.responses.extend([batch(11, row1, row2, None, row1), batch("12", row1, row2)])
    async with LongPoll(api, db, lease) as poll:
        assert await poll.step() is PollOutcome.INITIALIZED
        assert db.cursor.ts == "10" and http.calls == []
        assert await poll.step() is PollOutcome.ACCEPTED
        keys = list(db.inbox)
        assert len(keys) == 3 and db.cursor.ts == "11"
        assert [row.peer_id for row in db.inbox.values()] == [2_000_000_001, 2_000_000_002, None]
        db.pending.clear()  # completed keys are still durable
        assert await poll.step() is PollOutcome.ACCEPTED
        assert list(db.inbox) == keys and db.cursor.ts == "12"
    assert api.calls == [("groups.getLongPollServer", {"group_id": GROUP})]
    assert http.closed and http.options["timeout"].total > 25
    assert not http.options["trust_env"] and "Authorization" not in http.options["headers"]
    assert http.calls[0] == (SERVER, {"params": {"act": "a_check", "key": KEY, "ts": "10",
                                               "wait": "25"}, "allow_redirects": False})


async def test_failed_1_2_3_preserves_or_replaces_durable_cursor_correctly(http):
    initial = PollCursor("17", revision=2)
    db, api, lease = await setup(cursor=initial)
    api.responses.extend([api.server(ts="99", key="new-key"), api.server(ts="3", key="reset")])
    http.responses.extend([Response({"failed": 2}), Response({"failed": 1, "ts": "18"}),
                           Response({"failed": 3}), batch(4)])
    async with LongPoll(api, db, lease) as poll:
        assert await poll.step() is PollOutcome.REFRESHED
        assert db.cursor == initial
        assert await poll.step() is PollOutcome.GAP
        assert db.cursor == PollCursor("18", revision=3, gap=PollGap(
            GapReason.HISTORY_EXPIRED, "17", "18", 3,
        ))
        assert await poll.step() is PollOutcome.GAP
        marker = PollGap(GapReason.SERVER_RESET, "18", "3", 4)
        assert db.cursor == PollCursor("3", revision=4, generation=1, gap=marker)
        assert await poll.step() is PollOutcome.ACCEPTED
        assert db.cursor == PollCursor("4", revision=5, generation=1, gap=marker)
    checks = [kwargs["params"] for _, kwargs in http.calls]
    assert [(p["ts"], p["key"]) for p in checks] == [
        ("17", KEY), ("17", "new-key"), ("18", "new-key"), ("3", "reset"),
    ]


async def test_failed_3_api_errors_propagate_and_later_resume_refresh(http):
    db, api, lease = await setup(cursor=PollCursor("44"))
    denied = VkApiError(5)
    network = VkTransientError("temporary")
    api.responses.extend([denied, network, api.server(ts="4")])
    http.responses.append(Response({"failed": 3}))
    async with LongPoll(api, db, lease) as poll:
        for error in (denied, network):
            with pytest.raises(type(error)) as exc:
                await poll.step()
            assert exc.value is error and db.cursor == PollCursor("44")
        assert await poll.step() is PollOutcome.GAP
        assert db.cursor == PollCursor("4", revision=1, generation=1, gap=PollGap(
            GapReason.SERVER_RESET, "44", "4", 1,
        ))
        assert len(http.calls) == 1
    assert denied.code == 5


async def test_backpressure_and_rollback_do_not_emit_partial_batch(http):
    db, api, lease = await setup(cursor=PollCursor("10"))
    db.capacity = 0
    http.responses.append(batch(11, message(1), message(2)))
    async with LongPoll(api, db, lease) as poll:
        assert await poll.step() is PollOutcome.BACKPRESSURE
        assert not http.calls and not api.calls
        db.capacity = 1
        assert await poll.step() is PollOutcome.BACKPRESSURE
        assert not db.inbox and db.cursor == PollCursor("10")
        db.capacity = 2
        db.fail_commit = True
        with pytest.raises(RuntimeError, match="write failed"):
            await poll.step()
        assert not db.inbox and db.cursor == PollCursor("10")
        db.fail_commit = False
        assert await poll.step() is PollOutcome.ACCEPTED
        assert [row.event.cmid for row in db.inbox.values()] == [1, 2]
        assert len(http.calls) == 1 and db.cursor.ts == "11"


@pytest.mark.parametrize("gap", [False, True])
async def test_fencing_is_checked_at_commit_after_network(gap, http):
    db, api, lease = await setup(cursor=PollCursor("10"))
    assert await db.acquire(GROUP, ttl_seconds=100) is None

    async def take_over():
        db.now = 101
        successor = await db.acquire(GROUP, ttl_seconds=100)
        assert successor.epoch > lease.epoch and not await db.renew(lease, ttl_seconds=100)
        await db.release(lease)
        assert db.active == successor

    response = Response({"failed": 1, "ts": "11"}) if gap else batch(11, message(1))
    response.on_enter = take_over
    http.responses.append(response)
    async with LongPoll(api, db, lease) as poll:
        assert await poll.step() is PollOutcome.FENCED
        assert await poll.step() is PollOutcome.FENCED
    assert len(http.calls) == 1 and db.cursor == PollCursor("10") and not db.inbox


async def test_same_epoch_same_ts_cursor_revision_fences_an_outstanding_response(http):
    cursor = PollCursor("10")
    db, api, lease = await setup(cursor=cursor)

    async def concurrent_commit():
        assert await db.commit(lease, PollCommit(cursor, "10")) is CommitResult.COMMITTED

    response = batch(11, message(1))
    response.on_enter = concurrent_commit
    http.responses.append(response)
    async with LongPoll(api, db, lease) as poll:
        assert await poll.step() is PollOutcome.FENCED
    assert db.cursor == PollCursor("10", revision=1) and not db.inbox


async def test_poll_cancellation_preserves_cursor_and_does_not_take_over_lease(http):
    db, api, lease = await setup(cursor=PollCursor("10"))
    http.responses.append(asyncio.CancelledError())
    async with LongPoll(api, db, lease) as poll:
        with pytest.raises(asyncio.CancelledError):
            await poll.step()
    assert db.cursor == PollCursor("10") and not db.inbox
    assert http.closed and db.active == lease
    await db.release(lease)
    assert (await db.acquire(GROUP, ttl_seconds=100)).epoch > lease.epoch


@pytest.mark.parametrize("url", ["http://lp.vk.test", "https://user:pass@lp.vk.test/poll",
                                 "https://lp.vk.test/poll?secret=private", "//lp.vk.test"])
async def test_invalid_urls_are_rejected_without_leaks(url, http):
    db, api, lease = await setup()
    api.responses = deque([api.server(url=url)])
    async with LongPoll(api, db, lease) as poll:
        with pytest.raises(LongPollProtocolError) as exc:
            await poll.step()
    assert url not in str(exc.value) and not http.calls and db.cursor.ts is None


@pytest.mark.parametrize(("response", "error"), [
    (Response(status=302), LongPollHttpError),
    (aiohttp.ClientConnectionError(f"{SERVER}?key={KEY}"), LongPollNetworkError),
    (asyncio.TimeoutError(f"{SERVER}?key={KEY}"), LongPollNetworkError),
    (Response({"failed": True}), LongPollProtocolError),
    (Response({"failed": 4}), LongPollProtocolError),
    (Response({"failed": 1}), LongPollProtocolError),
    (Response({"ts": {}, "updates": []}), LongPollProtocolError),
    (Response({"ts": "30", "updates": {}}), LongPollProtocolError),
    (Response({"ts": "30", "updates": [None] * 1001}), LongPollProtocolError),
    (Response(chunks=[b'{"ts":"1","ts":"2","updates":[]}']), LongPollProtocolError),
    (Response(chunks=[b"{" + b"[" * 2000]), LongPollProtocolError),
    (Response(content_length=long_poll.MAX_RESPONSE_BYTES + 1), LongPollProtocolError),
    (Response(chunks=[b"x" * (long_poll.MAX_RESPONSE_BYTES + 1)]), LongPollProtocolError),
])
async def test_http_and_wire_failures_do_not_change_cursor_or_leak_data(response, error, http):
    db, api, lease = await setup(cursor=PollCursor("10"))
    http.responses.append(response)
    async with LongPoll(api, db, lease) as poll:
        with pytest.raises(error) as exc:
            await poll.step()
    assert KEY not in str(exc.value) and SERVER not in str(exc.value)
    assert exc.value.__context__ is None
    assert db.cursor == PollCursor("10") and not db.inbox and len(http.calls) == 1
