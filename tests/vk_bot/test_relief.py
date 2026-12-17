from __future__ import annotations

import json

import pytest

from app.db.database import connect
from app.db.vk_storage.operations import operation_key
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.vk.domain import commands

from .test_runner import PEER, ingest, install_router, message, runtime


@pytest.mark.parametrize("mode", ["ok", "moved", "revoked", "fenced"])
async def test_un_grants_immunity_to_current_member_and_ends_only_local_mute(
    tmp_path, monkeypatch, mode,
):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        user = UserRef("vk", 16)
        mute = await workers.store.add_punishment(chat, user, "mute", source="auto",
                                                  effect="emulated", now=75, until=250)
        await workers.store.add_punishment(chat, user, "ban", source="manual",
                                           effect="emulated", now=75, until=250)
        await workers.store.add_punishment(chat, user, "mute", source="auto",
                                           effect="native", now=75, until=250)
        calls = 0

        async def call(method, params):
            nonlocal calls
            assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
            calls += 1
            if calls == 3:
                if mode == "fenced":
                    workers.clock.now += 46
                if mode == "moved":
                    conn = await connect(path)
                    try:
                        await conn.execute(
                            "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,),
                        )
                        await conn.commit()
                    finally:
                        await conn.close()
            return {"count": 2, "items": [
                {"member_id": 15, "is_admin": not (mode == "revoked" and calls == 3)},
                {"member_id": 16, "is_admin": False},
            ]}

        workers.client.call = call
        claim = await ingest(workers, message(text="/un 16"))
        await workers.handle(claim)
        await workers.handle(claim)
        if mode == "fenced":
            assert calls == 3  # the second explicit handle does not acquire a fresh fence
        ok = mode == "ok"
        assert await workers.store.immunity_until(chat, user, now=100) == (400 if ok else None)
        conn = await connect(path)
        try:
            rows = await conn.execute_fetchall("SELECT id, revoked_at FROM punishments")
            revoked = [tuple(row) for row in rows if row[1] is not None]
            assert revoked == ([(mute, 100)] if ok else [])
            assert len(await conn.execute_fetchall("SELECT id FROM events")) == int(ok)
            if ok:
                row, = await conn.execute_fetchall("SELECT params_json FROM vk_operations")
                assert "под защитой от автомодерации" in json.loads(row[0])["message"]
        finally:
            await conn.close()


@pytest.mark.parametrize(("command", "changed"), [
    ("/unmute 16", {"recent_mute", "old_mute"}), ("/unban 16", {"recent_ban"}),
    ("/unmuteall 1m", {"recent_mute"}), ("/unbanall 1m", {"recent_ban"}),
    ("/rollback 1m", {"recent_mute", "recent_ban"}), ("/rollback 30s", set()),
])
async def test_relief_respects_effect_window_expiry_and_org(
    tmp_path, monkeypatch, command, changed,
):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        other = await ScopedStore.open(path, bot_id=8)
        conn = await connect(path)
        try:
            target = UserRef("vk", 16)
            foreign = await other.allocate_chat(PEER, "conversation")

            async def seed(name, *, kind="mute", at=40, until=101, effect="emulated", store=None):
                return await (store or workers.store).add_punishment(
                    foreign if store is not None else chat, target, kind,
                    source="manual", effect=effect, reason=name, now=at, until=until,
                )

            await seed("old_org")
            await seed("other_bot", store=other)
            await conn.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            await conn.commit()
            await seed("recent_mute")
            await seed("old_mute", at=39)
            await seed("recent_ban", kind="ban", until=None)
            await seed("expired", until=100)
            await seed("not_emulated", effect="native")
            await seed("warning", kind="warn")

            async def call(method, params):
                assert (method, params["peer_id"]) == ("messages.getConversationMembers", PEER)
                # The member need not still be present to lift a local ban.
                return {"count": 1, "items": [{"member_id": 15, "is_admin": True}]}

            workers.client.call = call
            await workers.handle(await ingest(workers, message(text=command)))
            rows = await conn.execute_fetchall(
                "SELECT reason FROM punishments WHERE revoked_at=100",
            )
            assert {row[0] for row in rows} == changed
            events = await workers.store.recent_events(chat)
            if changed:
                assert events[0].action == f"manual:{command[1:].split()[0]}"
            else:
                assert not events
            reply = await workers.operations.get(
                7, operation_key("inbox-reply", "fixture", "0", PEER),
            )
            assert reply is not None
        finally:
            await conn.close()
            await other.close()
