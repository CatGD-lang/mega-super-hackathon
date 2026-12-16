import pytest

from app.vk.transport.capabilities import (
    REQUIRED_EVENTS,
    VkChatCapabilities,
    probe_chat_capabilities,
    probe_readiness,
)
from app.vk.transport.errors import VkAuthError, VkTransientApiError


class MethodStub:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def call(self, method, params):
        self.calls.append((method, params))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def settings(**overrides):
    return {"is_enabled": 1, "api_version": "5.199",
            "events": dict.fromkeys(REQUIRED_EVENTS, 1)} | overrides


async def test_readiness_only_checks_settings():
    client = MethodStub(settings())
    result = await probe_readiness(client, 9)
    assert result.configured
    assert result.issue is None
    assert client.calls == [("groups.getLongPollSettings", {"group_id": 9})]


@pytest.mark.parametrize(("response", "issue", "code"), [
    (settings(is_enabled=False), "disabled", None),
    (settings(is_enabled="1"), "invalid_settings", None),
    (settings(api_version="5.199.99"), "version_mismatch", None),
    (settings(events=[]), "invalid_settings", None),
    (VkAuthError(5), "api_failure", 5),
    (VkTransientApiError(6), "temporary_failure", 6),
])
async def test_readiness_fails_closed(response, issue, code):
    result = await probe_readiness(MethodStub(response), 9)
    assert not result.configured
    assert (result.issue, result.api_code) == (issue, code)


async def test_missing_event_is_not_configured():
    response = settings()
    del response["events"]["message_event"]
    result = await probe_readiness(MethodStub(response), 9)
    assert not result.configured
    assert result.issue == "missing_events"
    assert result.missing_events == {"message_event"}


async def test_admin_observation_does_not_grant_live_capabilities():
    client = MethodStub({"items": [{"member_id": -9, "is_admin": True, "can_kick": True}]})
    result = await probe_chat_capabilities(client, 9, 2_000_000_001)
    assert result == VkChatCapabilities(admin_observed=True)
    assert client.calls == [("messages.getConversationMembers", {"peer_id": 2_000_000_001})]
    assert not any((result.full_message_stream, result.incoming_user_edits, result.delete_for_all,
                    result.kick, result.pin, result.targeted_unpin))


@pytest.mark.parametrize("items", [
    [{"member_id": 9, "is_admin": True}],
    [{"member_id": -9, "is_admin": "true"}],
    [{"member_id": -9}],
    [{"member_id": -9, "is_admin": True}, {"member_id": -9, "is_admin": False}],
])
async def test_missing_or_untrusted_role_is_unknown(items):
    result = await probe_chat_capabilities(MethodStub({"items": items}), 9, 2_000_000_001)
    assert result.admin_observed is None


async def test_invalid_scope_is_never_probed():
    client = MethodStub(None)
    assert not (await probe_readiness(client, 0)).configured
    assert (await probe_chat_capabilities(client, 9, 123)).admin_observed is None
    assert client.calls == []
