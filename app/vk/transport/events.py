"""Bounded VK 5.199 wire normalization; observations are not permissions."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import ClassVar

CHAT_BASE = 2_000_000_000
MAX_UPDATES = 1000
MAX_TEXT = 16_384
MAX_ATTACHMENTS = 32
MAX_QUOTE_DEPTH = 4
MAX_QUOTES = 16
_INT_MAX = 2**63 - 1
_TAG = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
_MEMBERSHIP = frozenset({"chat_invite_user", "chat_invite_user_by_link", "chat_kick_user"})
_SERVICE = _MEMBERSHIP | {
    "chat_pin_message", "chat_unpin_message", "chat_title_update",
    "chat_photo_update", "chat_photo_remove",
}
_SUPPORTED = frozenset({
    "message_new", "message_reply", "message_edit", "message_event", "message_allow",
    "message_deny",
})


@dataclass(frozen=True, slots=True)
class ClientCapabilities:
    keyboard: bool = False
    inline_keyboard: bool = False
    button_actions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MediaRef:
    kind: str
    owner_id: int | None = None
    object_id: int | None = None
    url: str | None = field(default=None, repr=False)  # user link; never a fetch target


@dataclass(frozen=True, slots=True)
class Quote:
    native_author_id: int
    text: str = field(repr=False)
    # Only an explicit same-peer reply gets an actionable scope. Not forwards.
    native_peer_id: int | None = None
    cmid: int | None = None
    reply: Quote | None = None
    forwards: tuple[Quote, ...] = ()
    media_refs: tuple[MediaRef, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    platform: ClassVar[str] = "vk"
    bot_id: int
    native_peer_id: int
    native_author_id: int
    occurred_at: int | None = None
    chat_id: int | None = None  # resolved by scoped storage, never derived from peer
    cmid: int | None = None  # missing means no confirmed target for message mutations
    global_id: int | None = None
    text: str = field(default="", repr=False)
    reply: Quote | None = None
    forwards: tuple[Quote, ...] = ()
    media_refs: tuple[MediaRef, ...] = ()
    capabilities: ClientCapabilities = ClientCapabilities()


@dataclass(frozen=True, slots=True, kw_only=True)
class IncomingMessage(Event):
    payload_json: str | None = field(default=None, repr=False)  # text-button hint only


@dataclass(frozen=True, slots=True, kw_only=True)
class OutgoingMessage(Event):
    random_id: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class IncomingEdit(Event):
    """An observed bot edit, for reconciliation only (not inbound user edits)."""

    update_time: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ServiceAction(Event):
    action: str
    target_cmid: int | None = None
    title: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class MemberChange(ServiceAction):
    """A hint to reconcile membership. Not proof of a transition, role or adder."""

    member_id: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ButtonPress(Event):
    event_id: str = field(repr=False)
    payload_json: str = field(repr=False)  # untrusted; no identity or permission claims


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectMessagePermission(Event):
    allowed: bool


NormalizedEvent = (
    IncomingMessage | OutgoingMessage | IncomingEdit | ServiceAction | MemberChange
    | ButtonPress | DirectMessagePermission
)


@dataclass(frozen=True, slots=True)
class Delivery:
    delivery_key: str
    peer_id: int | None
    event: NormalizedEvent | None = None
    diagnostic: str | None = None  # fixed code, no raw update


class _BadEvent(Exception):
    pass


def _integer(value: object, minimum: int = -_INT_MAX) -> int | None:
    return value if type(value) is int and minimum <= value <= _INT_MAX else None


def _string(value: object, limit: int, *, empty: bool = True) -> str | None:
    if not isinstance(value, str) or len(value) > limit or (not value and not empty):
        return None
    try:
        value.encode("utf-8")
    except UnicodeError:
        return None
    return value


def _required_int(data: dict, key: str, minimum: int = -_INT_MAX) -> int:
    value = _integer(data.get(key), minimum)
    if value is None or value == 0:
        raise _BadEvent
    return value


def _tag(value: object) -> str | None:
    return value if isinstance(value, str) and _TAG.fullmatch(value) else None


def _digest(*parts: object) -> str:
    encoded = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _media(data: dict) -> tuple[MediaRef, ...]:
    attachments = data.get("attachments")
    refs = []
    # VK also sends locations as a top-level object. Never retain the coordinates.
    if isinstance(data.get("geo"), dict) and data["geo"]:
        refs.append(MediaRef("geo"))
    if not isinstance(attachments, list):
        return tuple(refs)
    for item in attachments[:MAX_ATTACHMENTS - len(refs)]:
        kind = _tag(item.get("type")) if isinstance(item, dict) else None
        if kind is None:
            continue
        body = item.get(kind)
        body = body if isinstance(body, dict) else {}
        refs.append(MediaRef(
            kind,
            _integer(body.get("owner_id")) or None,
            _integer(body.get("id"), 1),
            _string(body.get("url"), 2048) if kind == "link" else None,
        ))
    return tuple(refs)


def _quote(
    data: object, *, depth: int, budget: list[int], same_peer: int | None = None,
) -> Quote | None:
    if depth > MAX_QUOTE_DEPTH or not budget[0] or not isinstance(data, dict):
        return None
    author = _integer(data.get("from_id"))
    text = _string(data.get("text"), MAX_TEXT)
    if not author or text is None:
        return None
    budget[0] -= 1
    peer = _integer(data.get("peer_id"))
    scoped = same_peer is not None and peer == same_peer and "action" not in data
    return Quote(
        author, text, peer if scoped else None,
        _integer(data.get("conversation_message_id"), 1) if scoped else None,
        _quote(data.get("reply_message"), depth=depth + 1, budget=budget),
        _forwards(data, depth=depth + 1, budget=budget), _media(data),
    )


def _forwards(data: dict, *, depth: int, budget: list[int]) -> tuple[Quote, ...]:
    forwards = data.get("fwd_messages")
    if not isinstance(forwards, list):
        return ()
    return tuple(
        quote for item in forwards[:budget[0]]
        if (quote := _quote(item, depth=depth, budget=budget)) is not None
    )


def _capabilities(data: object) -> ClientCapabilities:
    if not isinstance(data, dict):
        return ClientCapabilities()
    actions = data.get("button_actions")
    return ClientCapabilities(
        data.get("keyboard") is True, data.get("inline_keyboard") is True,
        tuple(tag for item in actions[:16] if (tag := _tag(item)))
        if isinstance(actions, list) else (),
    )


def _message(kind: str, data: dict, group_id: int) -> NormalizedEvent | None:
    client_info = None
    if kind == "message_new":
        client_info = data.get("client_info")
        data = data.get("message")
        if not isinstance(data, dict):
            raise _BadEvent
    peer = _required_int(data, "peer_id")
    author = _required_int(data, "from_id")
    date = _integer(data.get("date"), 0)
    text = _string(data.get("text"), MAX_TEXT)
    if peer == CHAT_BASE or date is None or text is None:
        raise _BadEvent
    base = dict(
        bot_id=group_id, native_peer_id=peer, native_author_id=author, occurred_at=date,
        cmid=_integer(data.get("conversation_message_id"), 1),
        global_id=_integer(data.get("id"), 1),
    )
    if kind == "message_new" and "action" in data:
        action_data = data["action"]
        action = _tag(action_data.get("type")) if isinstance(action_data, dict) else None
        if action is None:
            raise _BadEvent
        if peer <= CHAT_BASE or action not in _SERVICE:
            return None
        if action in _MEMBERSHIP:
            return MemberChange(
                **base, action=action, member_id=_integer(action_data.get("member_id")) or None,
            )
        return ServiceAction(
            **base, action=action,
            target_cmid=_integer(action_data.get("conversation_message_id"), 1)
            if action in {"chat_pin_message", "chat_unpin_message"} else None,
            title=_string(action_data.get("text"), 256) if action == "chat_title_update" else None,
        )
    if kind == "message_new":
        out = data.get("out", 0)
        if type(out) not in (int, bool) or out not in (0, 1):
            raise _BadEvent
        if author == -group_id or out:
            return None
    if kind == "message_reply" and (author != -group_id or "action" in data):
        return None
    if kind == "message_edit" and author != -group_id:
        return None
    budget = [MAX_QUOTES]
    base.update(
        text=text, reply=_quote(data.get("reply_message"), depth=1, budget=budget, same_peer=peer),
        forwards=_forwards(data, depth=1, budget=budget), media_refs=_media(data),
        capabilities=_capabilities(client_info),
    )
    if kind == "message_edit":
        return IncomingEdit(**base, update_time=_integer(data.get("update_time"), 1))
    if kind == "message_reply":
        return OutgoingMessage(**base, random_id=_integer(data.get("random_id")) or None)
    return IncomingMessage(**base, payload_json=_optional_payload(data.get("payload")))


def _payload(value: object) -> str:
    # VK schema uses a JSON string; also accept an already-decoded JSON object.
    if isinstance(value, str):
        value = json.loads(_string(value, 255, empty=False) or "")
    if not isinstance(value, dict):
        raise _BadEvent
    pending = [(value, 0)]
    budget = 64
    while pending:
        item, depth = pending.pop()
        budget -= 1
        if budget < 0 or depth > 4:
            raise _BadEvent
        if isinstance(item, dict) and len(item) <= 16:
            if any(_string(key, 255) is None for key in item):
                raise _BadEvent
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list) and len(item) <= 16:
            pending.extend((child, depth + 1) for child in item)
        elif not (item is None or type(item) in (bool, float) or _integer(item) is not None
                  or _string(item, 255) is not None):
            raise _BadEvent
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False)
    if len(encoded) > 255:
        raise _BadEvent
    return encoded


def _optional_payload(value: object) -> str | None:
    try:
        return _payload(value)
    except (_BadEvent, ValueError, RecursionError):
        return None


def _event(kind: str, data: object, group_id: int) -> NormalizedEvent | None:
    if not isinstance(data, dict):
        raise _BadEvent
    if kind in {"message_new", "message_reply", "message_edit"}:
        return _message(kind, data, group_id)
    actor = _required_int(data, "user_id", 1)
    if actor >= CHAT_BASE:
        raise _BadEvent
    if kind == "message_event":
        peer = _required_int(data, "peer_id", 1)
        event_id = _string(data.get("event_id"), 256, empty=False)
        if event_id is None or (peer <= CHAT_BASE and peer != actor):
            raise _BadEvent
        cmid = _integer(data.get("conversation_message_id"), 1)
        if "conversation_message_id" in data and cmid is None:
            raise _BadEvent
        return ButtonPress(
            bot_id=group_id, native_peer_id=peer, native_author_id=actor, cmid=cmid,
            event_id=event_id, payload_json=_payload(data.get("payload")),
        )
    if kind == "message_allow" and _string(data.get("key"), 256) is None:
        raise _BadEvent
    return DirectMessagePermission(
        bot_id=group_id, native_peer_id=actor, native_author_id=actor,
        allowed=kind == "message_allow",
    )


def _delivery_key(kind: str, event: NormalizedEvent, fallback: str) -> str:
    scope = (event.bot_id, kind, event.native_peer_id)
    if isinstance(event, ButtonPress):
        return _digest(*scope, "button", event.native_author_id, event.event_id)
    if event.cmid is None:
        return fallback
    if isinstance(event, ServiceAction):
        return _digest(*scope, "service", event.cmid, event.action)
    if isinstance(event, IncomingEdit):
        return _digest(*scope, "revision", event.cmid, asdict(event))
    return _digest(*scope, "message", event.cmid)


def normalize_batch(
    updates: list[object], *, group_id: int, generation: int, from_ts: str, to_ts: str,
) -> tuple[Delivery, ...]:
    """Keep wire order; ignore unsupported types, retain safe dead letters for bad shapes.

    The request cursor and wire position identify a replay when no stable event ID
    is available. Generation distinguishes positions reused after a server reset.
    """
    if not isinstance(updates, list) or len(updates) > MAX_UPDATES:
        raise ValueError("Invalid VK update batch")
    deliveries = []
    for index, update in enumerate(updates):
        fallback = _digest(group_id, "position", generation, from_ts, to_ts, index)
        try:
            if not isinstance(update, dict):
                raise _BadEvent
            kind = _tag(update.get("type"))
            if not kind or _integer(update.get("group_id"), 1) != group_id:
                raise _BadEvent
            if kind not in _SUPPORTED:
                continue
            event = _event(kind, update.get("object"), group_id)
        except (_BadEvent, ValueError, RecursionError):
            deliveries.append(Delivery(fallback, None, diagnostic="malformed_update"))
            continue
        if event is not None:
            envelope_id = _string(update.get("event_id"), 256, empty=False)
            if envelope_id is not None:
                fallback = _digest(group_id, kind, event.native_peer_id, "envelope", envelope_id)
            deliveries.append(Delivery(_delivery_key(kind, event, fallback),
                                       event.native_peer_id, event))
    return tuple(deliveries)
