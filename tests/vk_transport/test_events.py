import json

import pytest

from app.vk.transport.events import (
    CHAT_BASE,
    MAX_ATTACHMENTS,
    MAX_QUOTE_DEPTH,
    MAX_QUOTES,
    MAX_UPDATES,
    ButtonPress,
    DirectMessagePermission,
    IncomingEdit,
    IncomingMessage,
    MemberChange,
    OutgoingMessage,
    ServiceAction,
    normalize_batch,
)

GROUP, PEER = 42, CHAT_BASE + 1


def update(kind="message_new", *, group=GROUP, **changes):
    message = dict(peer_id=PEER, from_id=7, id=0, conversation_message_id=12,
                   date=123, text="Привет 🐈") | changes
    body = {"message": message, "client_info": {}} if kind == "message_new" else message
    return {"group_id": group, "type": kind, "object": body}


def normalize(*updates, group=GROUP, generation=0, ts="1"):
    return normalize_batch(list(updates), group_id=group, generation=generation,
                           from_ts=ts, to_ts="2")


def test_messages_are_scoped_by_group_peer_kind_and_cmid():
    event = update()
    incoming, next_peer, outgoing = normalize(
        event, update(peer_id=PEER + 1), update("message_reply", from_id=-GROUP, random_id=-8),
    )
    another_group, = normalize(update(group=GROUP + 1), group=GROUP + 1)
    dm, = normalize(update(peer_id=7))
    assert len({d.delivery_key for d in (incoming, next_peer, outgoing, another_group, dm)}) == 5
    assert normalize(event, ts="9")[0].delivery_key == incoming.delivery_key
    assert isinstance(incoming.event, IncomingMessage)
    assert incoming.event.platform == "vk"
    assert incoming.event.native_peer_id == PEER and incoming.event.chat_id is None
    assert incoming.event.cmid == 12 and incoming.event.global_id is None
    assert incoming.event.occurred_at == 123 and incoming.event.text == "Привет 🐈"
    assert isinstance(outgoing.event, OutgoingMessage) and outgoing.event.random_id == -8
    assert normalize(update(from_id=-GROUP), update(out=1)) == ()


def test_outgoing_feed_echo_requires_a_message_from_this_community():
    assert normalize(
        update("message_reply", from_id=-GROUP - 1),
        update("message_reply", from_id=7),
        update("message_reply", from_id=-GROUP, action={"type": "chat_title_update"}),
    ) == ()


def test_known_bot_edits_use_revision_and_unknown_inbound_edits_are_ignored():
    one, two, three = normalize(
        update("message_edit", from_id=-GROUP, update_time=200, text="one"),
        update("message_edit", from_id=-GROUP, update_time=200, text="two"),
        update("message_edit", from_id=-GROUP, update_time=201, text="one"),
        update("message_edit", from_id=7, update_time=200),
    )
    assert isinstance(one.event, IncomingEdit)
    assert len({d.delivery_key for d in (one, two, three)}) == 3


def test_bounded_quotes_media_and_client_caps():
    nested = reply = dict(peer_id=PEER, conversation_message_id=8, from_id=9, text="quoted")
    for _ in range(10):
        nested["reply_message"] = nested = {"from_id": 9, "text": "nested"}
    link = {"type": "link", "link": {"url": "https://example.test/target"}}
    row = update(reply_message=reply, fwd_messages=[reply] * 40,
                 attachments=[link] * 40, payload='{"handle":"test"}')
    row["object"]["client_info"] = {"keyboard": True, "inline_keyboard": 1,
                                  "button_actions": ["callback", "text", {}]}
    entry, = normalize(row)
    event = entry.event
    assert isinstance(event, IncomingMessage) and event.reply is not None
    assert event.reply.cmid == 8 and event.reply.native_peer_id == PEER
    quote = event.reply
    for _ in range(MAX_QUOTE_DEPTH - 1):
        quote = quote.reply
    assert quote.reply is None
    assert len(event.forwards) <= MAX_QUOTES - MAX_QUOTE_DEPTH
    assert all(q.cmid is None and q.native_peer_id is None for q in event.forwards)
    assert len(event.media_refs) == MAX_ATTACHMENTS
    assert event.media_refs[0].url == "https://example.test/target"
    assert event.capabilities.keyboard and not event.capabilities.inline_keyboard
    assert event.capabilities.button_actions == ("callback", "text")
    assert event.payload_json == '{"handle":"test"}'
    for reply in ({"peer_id": PEER + 1}, {"peer_id": PEER, "action": {}}, {}):
        row = update(reply_message=dict(conversation_message_id=8, from_id=9, text="q") | reply)
        assert normalize(row)[0].event.reply.cmid is None


def test_service_actions_cannot_enter_the_message_or_confirm_membership():
    records = normalize(
        update(action={"type": "chat_invite_user", "member_id": -GROUP}),
        update(action={"type": "chat_invite_user_by_link"}),
        update(action={"type": "chat_kick_user", "member_id": -GROUP}),
        update(action={"type": "chat_pin_message", "conversation_message_id": 10}),
        update(action={"type": "chat_unpin_message", "conversation_message_id": 10}),
        update(action={"type": "chat_title_update", "text": "new title"}),
        update(action={"type": "chat_photo_update"}),
        update(action={"type": "unknown_action"}),
        update(action="chat_invite_user", action_mid=5),
    )
    assert len(records) == 8
    assert len({r.delivery_key for r in records}) == 8
    add, link, kick, pin, unpin, title, photo, malformed = (r.event for r in records)
    assert all(isinstance(e, MemberChange) for e in (add, link, kick))
    assert add.member_id == -GROUP and link.member_id is None
    assert all(isinstance(e, ServiceAction) for e in (pin, unpin, title, photo))
    assert pin.cmid == 12 and pin.target_cmid == 10 and unpin.target_cmid == 10
    assert title.title == "new title" and photo.text == ""
    assert malformed is None and records[-1].diagnostic == "malformed_update"


def test_callback_uses_inner_event_id_and_outer_actor_peer():
    body = {"peer_id": PEER, "user_id": 7, "event_id": "ack-token",
            "payload": '{"user_id":999,"is_admin":true}', "conversation_message_id": 1}
    row = {"group_id": GROUP, "type": "message_event", "event_id": "different", "object": body}
    one, same, other_actor, other_peer = normalize(
        row, row | {"event_id": "another"}, row | {"object": body | {"user_id": 8}},
        row | {"object": body | {"peer_id": PEER + 1}},
    )
    assert one.delivery_key == same.delivery_key
    assert len({d.delivery_key for d in (one, other_actor, other_peer)}) == 3
    assert isinstance(one.event, ButtonPress)
    assert one.event.event_id == "ack-token" and one.event.native_author_id == 7
    assert json.loads(one.event.payload_json)["is_admin"] is True
    assert "ack-token" not in repr(one)


def test_dm_permission_and_positional_fallback_are_not_text_or_time_dedup():
    allow = {"group_id": GROUP, "type": "message_allow", "object": {"user_id": 8, "key": "raw"}}
    deny = allow | {"type": "message_deny", "object": {"user_id": 8}}
    same = update(conversation_message_id=0)
    first, second, allowed, denied = batch = normalize(same, same, allow, deny)
    assert first.delivery_key != second.delivery_key
    assert normalize(same, same, allow, deny) == batch
    assert normalize(same, generation=1)[0].delivery_key != first.delivery_key
    assert all(isinstance(d.event, DirectMessagePermission) for d in (allowed, denied))
    assert allowed.event.allowed and not denied.event.allowed and "raw" not in repr(allowed)
    stable = allow | {"event_id": "stable"}
    assert normalize(stable)[0].delivery_key == normalize(allow, stable, ts="8")[1].delivery_key


@pytest.mark.parametrize("kind", ["message_read", "message_typing_state", "typing_state",
                                  "group_join", "group_leave", "wall_reply_delete"])
def test_unavailable_or_irrelevant_events_are_not_routed(kind):
    assert normalize(update(kind)) == ()


def test_bad_event_shapes_do_not_stop_the_rest_of_the_batch():
    button = {"group_id": GROUP, "type": "message_event", "object": {
        "user_id": True, "peer_id": PEER, "event_id": "callback", "payload": {},
    }}
    bad_payload = button | {"object": button["object"] | {"user_id": 7, "payload": "x" * 256}}
    records = normalize(
        [], update(group=GROUP + 1), update(text="\ud800"), update(peer_id=True),
        update() | {"object": []}, button, bad_payload, update(),
    )
    assert len(records) == 8
    assert all(d.event is None and d.diagnostic == "malformed_update" for d in records[:-1])
    assert isinstance(records[-1].event, IncomingMessage)
    with pytest.raises(ValueError, match="Invalid VK update batch"):
        normalize_batch([None] * (MAX_UPDATES + 1), group_id=GROUP, generation=0,
                        from_ts="1", to_ts="2")
