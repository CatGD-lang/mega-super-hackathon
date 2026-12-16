from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from app.analysis.base import ActionHint, Category, Finding, Severity, Verdict, VerdictAction
from app.db.database import connect, init_db
from app.db.incident_text_store import SqliteIncidentTextStore
from app.db.repositories import PendingDeleteRepository, Repositories
from app.db.vk_storage.scoped import (
    VK_CHAT_ID_FIRST,
    VK_CHAT_ID_MIN,
    ChatRef,
    MessageRef,
    ScopedStore,
    ScopeError,
    UserRef,
    verify_scoped_schema,
)

NOW = 1_800_000_000
PEER = 2_000_000_042
VK_USER = UserRef("vk", 18)
TG_USER = UserRef("telegram", 18)


@pytest.fixture
async def stores(tmp_path):
    path = tmp_path / "common.db"
    tg = await connect(path)
    try:
        await init_db(tg)
        a = await ScopedStore.open(path, bot_id=101)
        try:
            b = await ScopedStore.open(path, bot_id=202)
            try:
                yield path, tg, a, b
            finally:
                await b.close()
        finally:
            await a.close()
    finally:
        await tg.close()


async def _org(conn, chat: ChatRef, org_id: int) -> None:
    await conn.execute(
        "INSERT OR IGNORE INTO portal_orgs(id, owner_telegram_id, name, created_at) "
        "VALUES (?, ?, ?, ?)",
        (org_id, org_id, "test", NOW),
    )
    await conn.execute(
        "UPDATE chats SET org_id = ? WHERE platform = ? AND chat_id = ?",
        (org_id, chat.platform, chat.chat_id),
    )
    await conn.commit()


async def test_allocates_atomically_and_deduplicates_across_connections(stores):
    path, conn, a, b = stores
    duplicate = await ScopedStore.open(path, bot_id=101)
    try:
        refs = await asyncio.gather(
            a.allocate_chat(PEER, "conversation", title="first", now=NOW),
            duplicate.allocate_chat(PEER, "conversation", now=NOW),
            b.allocate_chat(PEER, "conversation", now=NOW),
        )
    finally:
        await duplicate.close()
    first, repeated, other = refs
    assert first == repeated == await a.resolve_chat(PEER)
    assert {first.chat_id, other.chat_id} == {VK_CHAT_ID_FIRST, VK_CHAT_ID_FIRST - 1}
    assert (await a.get_chat(first)).title == "first"
    assert await a.resolve_chat(PEER + 1) is None
    dm = await a.allocate_chat(18, "dm", now=NOW)
    assert (dm.chat_id, dm.peer_kind) == (VK_CHAT_ID_FIRST - 2, "dm")
    with pytest.raises(ScopeError, match="kind changed"):
        await a.allocate_chat(18, "conversation")
    async with conn.execute("SELECT next_chat_id FROM vk_chat_id_counter WHERE id = 1") as cur:
        assert (await cur.fetchone())[0] == VK_CHAT_ID_FIRST - 3


async def test_counter_exhaustion_does_not_reuse_ids(stores):
    _, conn, a, _ = stores
    await conn.execute("UPDATE vk_chat_id_counter SET next_chat_id = ?", (VK_CHAT_ID_MIN,))
    await conn.commit()
    last = await a.allocate_chat(PEER, "conversation", now=NOW)
    assert last.chat_id == VK_CHAT_ID_MIN
    with pytest.raises(RuntimeError, match="exhausted"):
        await a.allocate_chat(PEER + 1, "conversation")
    assert await a.allocate_chat(PEER, "conversation") == last
    assert await a.resolve_chat(PEER + 1) is None


async def test_exact_pk_order_is_required_on_open(stores):
    path, conn, _, _ = stores
    await verify_scoped_schema(conn)
    await conn.execute("DROP TABLE staff")
    await conn.execute(
        "CREATE TABLE staff(platform TEXT, chat_id INT, user_id INT, "
        "PRIMARY KEY (chat_id, platform, user_id))"
    )
    await conn.commit()
    with pytest.raises(RuntimeError, match="unexpected primary key for staff"):
        await ScopedStore.open(path, bot_id=101)


async def test_shared_crud_is_scoped_and_tg_dtos_and_calls_unchanged(stores):
    _, conn, a, b = stores
    tg = Repositories.from_connection(conn, platform="telegram")
    ca = await a.allocate_chat(PEER, "conversation")
    cb = await b.allocate_chat(PEER, "conversation")
    assert not hasattr(a, "conn")
    assert (await tg.chats.get_or_create(-100)).chat_id == -100
    assert [chat.chat_id for chat in await tg.chats.list_enabled()] == [-100]
    with pytest.raises(ScopeError):
        await a.add_whitelist(cb, VK_USER)
    with pytest.raises(ScopeError):
        await a.add_whitelist(ca, TG_USER)
    with pytest.raises(ScopeError):
        await a.add_whitelist(replace(cb, bot_id=a.bot_id), VK_USER)
    with pytest.raises(ScopeError):
        await a.add_whitelist(replace(ca, native_peer_id=PEER + 1), VK_USER)

    assert (await tg.filters.upsert(-100, "spam", options={"tg": True})).options == {"tg": True}
    assert (await a.set_filter(ca, "spam", options={"vk": True})).options == {"vk": True}
    assert (await a.set_filter(ca, "spam", enabled=False)).enabled is False
    assert await b.list_filters(cb) == []
    assert await tg.filters.list(ca.chat_id) == []
    assert await a.add_whitelist(ca, VK_USER, actor=UserRef("vk", 12))
    assert (await a.list_whitelist(ca))[0].added_by == 12
    assert not await b.is_whitelisted(cb, VK_USER)
    assert await a.touch_user(ca, VK_USER, username="example", now=NOW)
    assert (await a.find_user(ca, "@EXAMPLE")).user_id == VK_USER.user_id
    assert await b.find_user(cb, "EXAMPLE") is None
    assert await tg.seen_users.get(ca.chat_id, VK_USER.user_id) is None

    assert await tg.staff.set_role(-100, TG_USER.user_id, "moderator") == "added"
    assert await a.set_staff_role(ca, VK_USER, "auditor") == "added"
    assert await a.set_staff_role(ca, VK_USER, "auditor") == "same"
    assert await a.set_staff_role(ca, VK_USER, "moderator") == "changed"
    assert await a.get_staff_role(ca, VK_USER) == "moderator"
    assert (await a.list_staff(ca))[0].user_id == VK_USER.user_id
    assert await tg.staff.get_role(ca.chat_id, VK_USER.user_id) is None
    assert await b.get_staff_role(cb, VK_USER) is None
    assert await a.remove_staff(ca, VK_USER)

    await a.grant_immunity(ca, VK_USER, until=NOW + 10, now=NOW)
    assert await a.immunity_until(ca, VK_USER, now=NOW) == NOW + 10
    assert await b.immunity_until(cb, VK_USER, now=NOW) is None
    assert await a.revoke_immunity(ca, VK_USER)
    warning = await a.add_warning(ca, VK_USER, now=NOW)
    assert await a.count_warnings(ca, VK_USER, now=NOW) == 1
    assert (await a.list_warnings(ca, VK_USER, now=NOW))[0].id == warning
    assert not await b.revoke_warning(cb, warning, now=NOW)
    assert not await tg.warnings.revoke(warning, now=NOW)
    assert await a.revoke_warning(ca, warning, now=NOW)


async def test_pending_delete_recovery_isolation(stores):
    _, conn, a, b = stores
    ca = await a.allocate_chat(PEER, "conversation")
    cb = await b.allocate_chat(PEER, "conversation")
    ma, mb = MessageRef(ca, 7), MessageRef(cb, 7)
    assert ma == MessageRef(ca, 7, global_id=99)
    assert ma != mb
    tg = PendingDeleteRepository(conn, platform="telegram")
    await tg.add(-100, 7, NOW)
    await tg.add(-100, 7, NOW + 10)
    await a.schedule_delete(ma, NOW - 1)
    await a.schedule_delete(ma, NOW)
    await b.schedule_delete(mb, NOW)
    assert [(m, row.delete_at) for m, row in await a.due_deletes(now=NOW)] == [(ma, NOW)]
    assert [m for m, _ in await b.due_deletes(now=NOW)] == [mb]
    assert await tg.list_due(now=NOW) == []
    assert [row.chat_id for row in await tg.list_all()] == [-100]
    assert not await tg.remove(ca.chat_id, ma.message_id)
    assert await a.remove_pending_delete(ma)
    assert [m for m, _ in await b.due_deletes(now=NOW)] == [mb]


async def test_log_destination_is_rechecked_after_relink(stores):
    _, conn, a, b = stores
    src = await a.allocate_chat(PEER, "conversation")
    dest = await a.allocate_chat(PEER + 1, "conversation")
    dm = await a.allocate_chat(18, "dm")
    foreign = await b.allocate_chat(PEER, "conversation")
    assert not await a.set_log_chat(src, dest)
    for chat in (src, dest, dm, foreign):
        await _org(conn, chat, 1)
    with pytest.raises(ScopeError):
        await a.set_log_chat(src, foreign)
    assert not await a.set_log_chat(src, dm)
    assert await a.set_log_chat(src, dest)
    assert await a.resolve_log_chat(src) == dest
    await _org(conn, dest, 2)
    assert await a.resolve_log_chat(src) is None
    assert await a.set_log_chat(src, None)


async def test_event_snapshot_and_exact_bot_chat_message_and_org_scope(stores):
    _, conn, a, b = stores
    ca = await a.allocate_chat(PEER, "conversation")
    other = await a.allocate_chat(PEER + 1, "conversation")
    cb = await b.allocate_chat(PEER, "conversation")
    await _org(conn, ca, 1)
    await _org(conn, other, 1)
    await _org(conn, cb, 2)
    msg = MessageRef(ca, 7, global_id=880)
    created = await a.add_event(ca, verdict="review", message=msg, user=VK_USER, now=NOW)
    await a.add_warning(ca, VK_USER, now=NOW)
    punishment = await a.add_punishment(
        ca, VK_USER, "mute", source="manual", effect="emulated", event_id=created, now=NOW
    )
    assert (await a.active_punishments(ca, VK_USER, now=NOW))[0].id == punishment
    assert not await b.revoke_punishment(cb, punishment, now=NOW)
    with pytest.raises(ValueError, match="scope"):
        await a.add_punishment(
            other, VK_USER, "mute", source="manual", effect="emulated", event_id=created
        )
    assert not await a.mark_event_action(other, created, "allow")
    assert not await b.mark_event_action(cb, created, "allow")
    assert await b.get_event(cb, created) is None
    assert (await a.get_event(ca, created)).message_id == 7
    assert [event.id for event in await a.recent_events(ca)] == [created]
    target = await a.delete_target(ca, created_at=NOW, event_id=created, org_id=1)
    assert (target.platform, target.bot_id, target.native_peer_id, target.message_id) == (
        "vk",
        101,
        PEER,
        7,
    )
    assert await a.delete_target(ca, created_at=NOW + 1, event_id=created, org_id=1) is None
    assert await a.delete_target(other, created_at=NOW, event_id=created, org_id=1) is None
    assert await a.delete_target(ca, created_at=NOW, event_id=created, org_id=2) is None

    async with conn.execute(
        "SELECT e.org_id, e.bot_id, p.org_id, p.effect, w.org_id FROM events e "
        "JOIN punishments p ON p.event_id = e.id "
        "JOIN warnings w ON w.platform = e.platform AND w.chat_id = e.chat_id WHERE e.id = ?",
        (created,),
    ) as cur:
        assert tuple(await cur.fetchone()) == (1, 101, 1, "emulated", 1)

    verdict = Verdict(
        55,
        VerdictAction.REVIEW,
        (Finding("spam", "test", Category.SPAM, Severity.HIGH, 55, ActionHint.REVIEW, "test"),),
    )
    assert await a.save_incident_text(ca, created, "  sample  ", verdict, now=NOW)
    assert await a.get_incident_text(ca, created, now=NOW) == "sample"
    assert await a.get_incident_text(other, created, now=NOW) is None
    assert await b.get_incident_text(cb, created, now=NOW) is None
    assert await SqliteIncidentTextStore(conn).get(created, now=NOW) is None
    assert await Repositories.from_connection(conn).events.get(created) is None

    await _org(conn, ca, 2)
    assert await a.get_event(ca, created) is None
    assert await a.list_punishments(ca, VK_USER) == []
    assert await a.active_punishments(ca, VK_USER, now=NOW) == []
    assert not await a.revoke_punishment(ca, punishment, now=NOW)
    assert await a.count_warnings(ca, VK_USER, now=NOW) == 0
    assert await a.get_incident_text(ca, created, now=NOW) is None
    assert await a.delete_target(ca, created_at=NOW, event_id=created, org_id=1) is None
    assert await a.delete_target(ca, created_at=NOW, event_id=created, org_id=2) is None
    assert not await a.save_incident_text(ca, created, "changed", verdict, now=NOW)
