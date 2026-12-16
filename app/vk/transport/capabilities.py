"""Read-only preflight: settings and observed role are not proof of live effects."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from .client import API_VERSION, JsonValue, VkParam
from .errors import VkApiError, VkError, VkTransientError

REQUIRED_EVENTS = frozenset({
    "message_new", "message_reply", "message_edit", "message_allow", "message_deny",
    "message_event",
})


class _MethodClient(Protocol):
    async def call(self, method: str, params: Mapping[str, VkParam]) -> JsonValue: ...


@dataclass(frozen=True)
class VkReadiness:
    """`configured` checks settings only; it is not runtime/stream readiness."""

    configured: bool = False
    issue: Literal[
        "api_failure", "temporary_failure", "invalid_settings", "disabled",
        "version_mismatch", "missing_events",
    ] | None = None
    api_code: int | None = None
    missing_events: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VkChatCapabilities:
    """Observed role, with pilot effects closed until independently verified."""

    admin_observed: bool | None = None
    api_code: int | None = None
    # Read-only probes must never grant these capabilities.
    full_message_stream: Literal[False] = False
    incoming_user_edits: Literal[False] = False
    delete_for_all: Literal[False] = False
    kick: Literal[False] = False
    pin: Literal[False] = False
    targeted_unpin: Literal[False] = False


def _flag(value: object) -> bool | None:
    return bool(value) if type(value) in {int, bool} and value in (0, 1) else None


async def probe_readiness(client: _MethodClient, group_id: int) -> VkReadiness:
    """Inspect Long Poll configuration without provisioning or requesting a poll key."""
    if type(group_id) is not int or group_id <= 0:
        return VkReadiness(issue="invalid_settings")
    try:
        settings = await client.call("groups.getLongPollSettings", {"group_id": group_id})
    except VkError as error:
        return VkReadiness(
            issue="temporary_failure" if isinstance(error, VkTransientError) else "api_failure",
            api_code=error.code if isinstance(error, VkApiError) else None,
        )
    if not isinstance(settings, dict) or (enabled := _flag(settings.get("is_enabled"))) is None:
        return VkReadiness(issue="invalid_settings")
    if not enabled:
        return VkReadiness(issue="disabled")
    if settings.get("api_version") != API_VERSION:
        return VkReadiness(issue="version_mismatch")
    events = settings.get("events")
    if not isinstance(events, dict):
        return VkReadiness(issue="invalid_settings")
    missing = frozenset(name for name in REQUIRED_EVENTS if _flag(events.get(name)) is not True)
    if missing:
        return VkReadiness(issue="missing_events", missing_events=missing)
    return VkReadiness(configured=True)


async def probe_chat_capabilities(
    client: _MethodClient, group_id: int, peer_id: int
) -> VkChatCapabilities:
    """Look for the group itself on the first member page; absence stays unknown."""
    if type(group_id) is not int or group_id <= 0:
        return VkChatCapabilities()
    if type(peer_id) is not int or peer_id <= 2_000_000_000:
        return VkChatCapabilities()
    try:
        response = await client.call("messages.getConversationMembers", {"peer_id": peer_id})
    except VkError as error:
        return VkChatCapabilities(api_code=error.code if isinstance(error, VkApiError) else None)
    if not isinstance(response, dict) or not isinstance(response.get("items"), list):
        return VkChatCapabilities()
    matches = [
        row for row in response["items"] if isinstance(row, dict)
        and type(row.get("member_id")) is int and row["member_id"] == -group_id
    ]
    if len(matches) != 1:
        return VkChatCapabilities()
    owner = _flag(matches[0].get("is_owner"))
    admin = _flag(matches[0].get("is_admin"))
    return VkChatCapabilities(admin_observed=True if owner is True else admin)
