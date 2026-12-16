import json
from contextlib import asynccontextmanager
from uuid import uuid4

import aiohttp
import pytest

from app.vk.transport.client import VkClient
from app.vk.transport.errors import (
    VkApiError,
    VkAuthError,
    VkBatchError,
    VkFatalError,
    VkFatalHttpError,
    VkTransientError,
    VkUnknownOutcome,
)


class MockHTTP:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    @asynccontextmanager
    async def post(self, url, **kwargs):
        self.requests.append((url, kwargs))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        yield reply


class Reply:
    def __init__(self, payload, status=200, headers=None):
        self.status = status
        self.raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.content = self
        self.headers = headers or {}

    async def iter_chunked(self, size):
        for offset in range(0, len(self.raw), size):
            yield self.raw[offset:offset + size]


def build(*responses, **kwargs):
    http = MockHTTP(*responses)
    return VkClient(http, f"fixture-{uuid4()}", **kwargs), http


def api_error(code):
    return Reply({"error": {"error_code": code, "error_msg": "do not disclose this"}})


async def test_long_poll_credentials_only_in_unwrapped_result():
    response = {"ts": "99", "key": "fake-poll-key", "server": "https://example.test/poll"}
    http = MockHTTP(Reply({"response": response}))
    client = VkClient(http, "fake-api-key")
    assert await client.call("groups.getLongPollServer", {"group_id": 9, "v": "old"}) == response
    [(url, options)] = http.requests
    assert url == "https://api.vk.ru/method/groups.getLongPollServer"
    assert options["data"] == {"group_id": "9", "v": "5.199"}
    assert options["headers"] == {"Authorization": "Bearer fake-api-key"}
    assert options["allow_redirects"] is False and options["ssl"] is True


async def test_http_redirect_never_followed():
    client, http = build(Reply(b"", 307))
    with pytest.raises(VkFatalHttpError) as caught:
        await client.call("groups.getLongPollServer", {"group_id": 9})
    assert caught.value.status == 307
    assert len(http.requests) == 1


@pytest.mark.parametrize("code", [7, 8, 14, 15, 100, 901, 935])
async def test_fatal_api_error_ignores_provider_text(code):
    client, http = build(api_error(code))
    with pytest.raises(VkFatalError) as caught:
        await client.call("groups.getLongPollServer", {"group_id": 9})
    assert isinstance(caught.value, VkApiError)
    assert caught.value.code == code
    assert str(caught.value) == f"VK API error {code}"
    assert len(http.requests) == 1


@pytest.mark.parametrize("code", [5, 27])
async def test_auth_failure_blocks_all_clients_for_same_token(code):
    token = f"fixture-{uuid4()}"
    http = MockHTTP(api_error(code))
    for _ in range(2):
        with pytest.raises(VkAuthError) as caught:
            await VkClient(http, token).call("groups.getLongPollServer", {"group_id": 9})
        assert caught.value.code == code
    assert len(http.requests) == 1


async def test_read_only_retries_are_bounded_and_network_exception_is_redacted():
    client, http = build(
        Reply(b"private body", 503), aiohttp.ClientConnectionError("private token"), max_attempts=2,
    )
    with pytest.raises(VkTransientError) as caught:
        await client.call("groups.getLongPollServer", {"group_id": 9})
    assert len(http.requests) == 2
    assert str(caught.value) == "VK network failure"
    assert caught.value.__context__ is None


async def test_short_deadline_stops_retry():
    client, http = build(api_error(10), timeout=0.1)
    with pytest.raises(VkTransientError):
        await client.call("groups.getLongPollServer", {"group_id": 9})
    assert len(http.requests) == 1


async def test_http_429_retry_after_is_shared_with_other_client_calls():
    client, http = build(Reply(b"", 429, {"Retry-After": "60"}), timeout=0.1, max_attempts=1)
    with pytest.raises(VkTransientError):
        await client.call("users.get", {"user_ids": [1]})
    with pytest.raises(VkTransientError, match="dispatch deadline expired"):
        await client.call("groups.getLongPollServer", {"group_id": 9})
    assert len(http.requests) == 1


@pytest.mark.parametrize("reply", [api_error(10), Reply(b"", 503), TimeoutError(), Reply(b"bad")])
async def test_ambiguous_mutation_is_not_replayed(reply):
    client, http = build(reply)
    with pytest.raises(VkUnknownOutcome):
        await client.call("messages.removeChatUser", {"chat_id": 17, "member_id": 6})
    assert len(http.requests) == 1


@pytest.mark.parametrize("code", [9, 29, 984])
async def test_long_flood_cooldowns_do_not_retry_inline(code):
    client, http = build(api_error(code), timeout=0.05)
    with pytest.raises(VkTransientError) as caught:
        await client.call("users.get", {"user_ids": [1]})
    assert caught.value.code == code
    with pytest.raises(VkTransientError):
        await client.call("users.get", {"user_ids": [2]})
    assert len(http.requests) == 1


async def test_send_rate_rejection_retries_exact_form():
    response = [{"peer_id": 99, "message_id": 0, "conversation_message_id": 3}]
    client, http = build(api_error(6), Reply({"response": response}))
    assert await client.call("messages.send", {
        "peer_ids": [99], "random_id": -123, "message": "текст", "dont_parse_links": True,
        "forward": {"peer_id": 99, "conversation_message_ids": [2], "is_reply": 1},
    }) == response
    first, second = [kwargs["data"] for _, kwargs in http.requests]
    assert first == second
    assert first["random_id"] == "-123" and first["peer_ids"] == "99"
    assert first["dont_parse_links"] == "1" and json.loads(first["forward"])["is_reply"] == 1


async def test_send_does_not_replay_partial_batch():
    client, http = build(Reply({"response": [
        {"peer_id": 10, "conversation_message_id": 8, "message_id": 0},
        {"peer_id": 20, "error": {"code": 6, "description": "secret"}},
    ]}))
    with pytest.raises(VkBatchError) as caught:
        await client.call("messages.send", {"peer_ids": [10, 20, 30], "random_id": 123})
    assert [(item.target_id, item.outcome, item.code) for item in caught.value.items] == [
        (10, "applied", None), (20, "rejected", 6), (30, "unknown", None),
    ]
    assert caught.value.items[0].conversation_message_id == 8
    assert len(http.requests) == 1 and "secret" not in repr(caught.value.items)


async def test_delete_items_require_confirmation_in_requested_peer():
    client, http = build(Reply({"response": [
        {"peer_id": 99, "conversation_message_id": 2, "response": 1},
        {"peer_id": 99, "conversation_message_id": 3, "response": 0,
         "error": {"code": 924, "description": "secret"}},
        {"peer_id": 88, "conversation_message_id": 4, "response": 1},
        {"peer_id": 99, "conversation_message_id": 5, "response": 0},
    ]}))
    with pytest.raises(VkBatchError) as caught:
        await client.call("messages.delete", {"peer_id": 99, "cmids": [2, 3, 4, 5],
                                               "delete_for_all": True})
    assert [item.outcome for item in caught.value.items] == [
        "applied", "rejected", "unknown", "unknown",
    ]
    assert caught.value.items[1].code == 924
    assert http.requests[0][1]["data"]["cmids"] == "2,3,4,5"


async def test_unconfirmed_mutation_does_not_count_as_success():
    client, http = build(Reply({"response": 0}))
    with pytest.raises(VkUnknownOutcome):
        await client.call("messages.unpin", {"peer_id": 9})
    assert len(http.requests) == 1


async def test_conflicting_envelope_is_not_eligible_for_retry():
    client, http = build(Reply({"response": 1, "error": {"error_code": 6}}))
    with pytest.raises(VkUnknownOutcome):
        await client.call("messages.unpin", {"peer_id": 9})
    assert len(http.requests) == 1


@pytest.mark.parametrize(("method", "params", "response"), [
    ("messages.send", {"peer_id": 3, "random_id": 7}, 31),
    ("messages.delete", {"message_ids": [31]}, [{"message_id": 31, "response": 1}]),
    ("messages.edit", {"peer_id": 3, "cmid": 2, "message": "text"}, 1),
    ("messages.pin", {"peer_id": 3, "cmid": 2}, {"conversation_message_id": 2}),
    ("messages.unpin", {"peer_id": 3}, 1),
    ("messages.sendMessageEventAnswer", {"peer_id": 3, "user_id": 3, "event_id": "abc"}, 1),
])
async def test_api_wire_names_and_unwrapped_results(method, params, response):
    client, http = build(Reply({"response": response}))
    assert await client.call(method, params) == response
    assert http.requests[0][0].endswith(f"/method/{method}")
    assert http.requests[0][1]["data"] == {
        **{key: "31" if key == "message_ids" else str(value) for key, value in params.items()},
        "v": "5.199",
    }


@pytest.mark.parametrize(("method", "params"), [
    ("groups.getLongPollServer", {"access_token": "secret"}),
    ("../../untrusted", {}),
    ("messages.send", {"peer_id": 1, "random_id": 0}),
    ("messages.send", {"peer_id": 1, "random_id": 2**31}),
])
async def test_invalid_input_never_reaches_http(method, params):
    client, http = build()
    with pytest.raises(VkFatalError):
        await client.call(method, params)
    assert not http.requests
