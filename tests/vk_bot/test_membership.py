from dataclasses import replace

import pytest

from app.commands import Access
from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.vk.domain.membership import Directory, Guard
from app.vk.transport.errors import VkTransientApiError
from app.vk.transport.events import IncomingMessage, MemberChange

PEER = 2_000_000_042
ACTOR = UserRef("vk", 18)
TARGET = UserRef("vk", 19)


class MembersAPI:
    rows = ()
    response = None

    def __init__(self):
        self.calls = []

    async def call(self, method, params):
        self.calls.append((method, params))
        assert method == "messages.getConversationMembers" and params["peer_id"] == PEER
        if isinstance(self.response, Exception):
            raise self.response
        offset = params["offset"]
        return self.response or {"count": len(self.rows), "items": list(self.rows[offset:offset+1])}


@pytest.fixture
async def directory(tmp_path):
    path = tmp_path / "vk.db"
    conn = await connect(path)
    try:
        await init_db(conn)
    finally:
        await conn.close()
    store = await ScopedStore.open(path, bot_id=101)
    api = MembersAPI()
    try:
        yield store, api, Directory(api, store, clock=lambda: 100)
    finally:
        await store.close()


async def test_dm_admin_only_for_own_dm(directory):
    store, api, subject = directory
    dm = await store.allocate_chat(ACTOR.user_id, "dm")
    event = IncomingMessage(bot_id=101, native_peer_id=18, native_author_id=18)
    assert await subject.access(event, dm) is Access.ADMIN
    for wrong in (
        replace(event, native_author_id=19), replace(event, bot_id=102),
        replace(event, chat_id=dm.chat_id + 1), replace(event, native_peer_id=19),
    ):
        assert await subject.access(wrong, dm) is Access.ALL
    assert not api.calls


async def test_roles_are_scoped_fresh_and_service_events_confer_nothing(directory):
    store, api, subject = directory
    chat = await store.allocate_chat(PEER, "conversation")
    event = IncomingMessage(bot_id=101, native_peer_id=PEER, native_author_id=18)
    other = await store.allocate_chat(PEER + 1, "conversation")
    await store.set_staff_role(other, ACTOR, "moderator")
    api.rows = ({"member_id": 19}, {"member_id": 18, "is_owner": True})
    assert await subject.access(event, chat) is Access.ADMIN
    assert [p["offset"] for _, p in api.calls] == [0, 1]
    api.rows = ({"member_id": 18, "is_owner": False},)
    assert await subject.access(event, chat) is Access.ALL
    await store.set_staff_role(chat, ACTOR, "auditor")
    assert await subject.access(event, chat) is Access.AUDITOR
    api.rows = ()
    assert await subject.access(event, chat) is Access.ALL
    api.rows = ({"member_id": 18, "is_admin": True},)
    hint = MemberChange(bot_id=101, native_peer_id=PEER, native_author_id=18,
                        action="chat_invite_user", member_id=18)
    assert await subject.access(hint, chat) is Access.ALL


@pytest.mark.parametrize("mode", ["left", "still-present", "unavailable", "partial", "wrong-cmid"])
async def test_departure_requires_both_service_message_and_complete_snapshot(
    directory, monkeypatch, mode,
):
    store, api, subject = directory
    chat = await store.allocate_chat(PEER, "conversation")
    event = MemberChange(bot_id=101, native_peer_id=PEER, native_author_id=18,
                         action="chat_kick_user", member_id=18, cmid=9, occurred_at=100)
    await store.set_staff_role(chat, ACTOR, "moderator")
    api.rows = ({"member_id": 18, "is_admin": True},)
    assert await subject.conversation_access(chat, ACTOR) is Access.ADMIN
    api.rows = ({"member_id": 18},) if mode == "still-present" else ({"member_id": -101},)
    if mode == "partial":
        api.response = {"count": 2, "items": []}
    elif mode == "unavailable":
        api.response = VkTransientApiError(6)
    call_members = api.call

    async def call(method, params):
        if method == "messages.getByConversationMessageId":
            assert params == {"peer_id": PEER, "conversation_message_ids": [9]}
            return {"count": 1, "items": [{
                "peer_id": PEER, "conversation_message_id": 10 if mode == "wrong-cmid" else 9,
                "date": 100, "action": {"type": "chat_kick_user", "member_id": 18},
            }]}
        return await call_members(method, params)

    monkeypatch.setattr(api, "call", call)
    assert await subject.verify_departure(event, chat) is (mode == "left")
    expect = Access.MODERATOR if mode == "still-present" else Access.ALL
    assert await subject.conversation_access(chat, ACTOR) is expect
    assert await store.get_staff_role(chat, ACTOR) == "moderator"


@pytest.mark.parametrize("bad", [
    {"count": True, "items": [{"member_id": 18, "is_admin": True}]},
    {"count": 2, "items": [{"member_id": 18, "is_admin": True}]},
    {"count": 1, "items": [{"member_id": 18, "is_admin": "true"}]},
    {"count": 1, "items": [{"member_id": 18, "is_admin": True, "peer_id": PEER + 1}]},
    {"count": 1, "items": [{"member_id": 18, "is_admin": True, "is_message_request": True}]},
    VkTransientApiError(6),
])
async def test_unverifiable_snapshot_does_not_grant_staff_or_admin(directory, bad):
    store, api, subject = directory
    chat = await store.allocate_chat(PEER, "conversation")
    await store.set_staff_role(chat, ACTOR, "moderator")
    api.response = bad
    assert await subject.conversation_access(chat, ACTOR) is Access.ALL


async def test_guard_requires_explicit_target_protection_and_bot_rights(directory):
    store, api, subject = directory
    chat = await store.allocate_chat(PEER, "conversation")
    actor = {"member_id": 18, "is_admin": True}
    bot = {"member_id": -101, "is_admin": True}
    target = {"member_id": 19, "is_owner": False, "is_admin": False, "can_kick": True}
    api.rows = (actor, bot, target)
    assert await subject.guard_target(chat, TARGET, actor=ACTOR, kick=True) is Guard.ALLOWED
    assert await subject.guard_target(chat, ACTOR, actor=ACTOR, kick=True) is Guard.DENIED
    api.rows = (actor, bot, {"member_id": 19, "can_kick": True})
    assert await subject.guard_target(chat, TARGET, actor=ACTOR, kick=True) is Guard.DENIED
    api.rows = (actor, target)
    assert await subject.guard_target(chat, TARGET, actor=ACTOR, kick=True) is Guard.DENIED
    api.rows = (actor, bot)
    assert await subject.guard_target(chat, TARGET, actor=ACTOR, kick=True) is Guard.NOT_FOUND
    api.rows = (actor, bot, target)
    await store.grant_immunity(chat, TARGET, until=101, now=100)
    assert await subject.guard_target(chat, TARGET, actor=ACTOR, kick=True) is Guard.DENIED
