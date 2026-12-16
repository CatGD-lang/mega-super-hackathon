"""Exercise the API/Long Poll boundary without a live community or SQLite."""

import json

from app.vk.transport import long_poll
from app.vk.transport.client import VkClient
from app.vk.transport.events import ButtonPress
from app.vk.transport.inbox import CommitResult, PollCursor, PollLease, PollState
from app.vk.transport.long_poll import LongPoll, PollOutcome


class _Reply:
    status = 200
    headers = {}
    content_length = None

    def __init__(self, value):
        self.content = self
        self.data = json.dumps(value).encode()

    async def iter_chunked(self, size):
        for offset in range(0, len(self.data), size):
            yield self.data[offset : offset + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass


class _Inbox:
    def __init__(self, lease):
        self.lease = lease
        self.cursor = PollCursor()
        self.deliveries = []

    async def poll_state(self, lease):
        assert lease == self.lease
        return PollState(self.cursor, True)

    async def commit(self, lease, change):
        assert lease == self.lease and change.expected == self.cursor
        self.deliveries.extend(change.deliveries)
        self.cursor = PollCursor(change.next_ts, self.cursor.revision + 1)
        return CommitResult.COMMITTED


async def test_real_client_discovery_poll_and_separate_button_ack(monkeypatch):
    endpoint = "https://lp.vk.test/poll"
    lease = PollLease(42, 1)
    inbox = _Inbox(lease)
    calls = []

    class ApiHttp:
        def post(self, url, *, data, headers, **options):
            assert headers == {"Authorization": "Bearer fixture-api-key"}
            assert options["allow_redirects"] is False
            calls.append(url)
            if url.endswith("/groups.getLongPollServer"):
                assert data == {"group_id": "42", "v": "5.199"}
                return _Reply({"response": {"server": endpoint, "key": "fixture-lp", "ts": "19"}})
            assert url.endswith("/messages.sendMessageEventAnswer")
            assert data == {"peer_id": "16", "user_id": "16", "event_id": "evt", "v": "5.199"}
            assert inbox.cursor.ts == "20"
            return _Reply({"response": 1})

    class PollHttp:
        def __init__(self, **options):
            assert options["trust_env"] is False

        def get(self, url, *, params, allow_redirects):
            assert str(url) == endpoint
            assert allow_redirects is False
            assert params == {"act": "a_check", "key": "fixture-lp", "ts": "19", "wait": "25"}
            return _Reply({"ts": "20", "updates": [{
                "type": "message_event", "group_id": 42,
                "object": {"peer_id": 16, "user_id": 16, "event_id": "evt", "payload": "{}"},
            }]})

        async def close(self):
            pass

    monkeypatch.setattr(long_poll.aiohttp, "ClientSession", PollHttp)
    client = VkClient(ApiHttp(), "fixture-api-key")
    async with LongPoll(client, inbox, lease) as poll:
        assert await poll.step() is PollOutcome.INITIALIZED
        assert await poll.step() is PollOutcome.ACCEPTED
    assert len(calls) == 1  # Accepting the batch does not answer the button.
    event = inbox.deliveries[0].event
    assert isinstance(event, ButtonPress)
    assert await client.call("messages.sendMessageEventAnswer", {
        "peer_id": event.native_peer_id, "user_id": event.native_author_id,
        "event_id": event.event_id,
    }) == 1
    assert len(calls) == 2
