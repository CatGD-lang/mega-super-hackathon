from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from app.commands import Access
from app.db.database import connect
from app.db.vk_storage.operations import OperationStatus
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import match_command, parse_arguments
from app.vk.domain.delivery import REPLY_TTL
from app.vk.domain.history import History
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.portal import PortalStore
from app.vk.domain.router import Router

from .test_runner import PEER, ingest, message, runtime


async def _write(path, sql, params=()):
    db = await connect(path)
    try:
        await db.execute(sql, params)
        await db.commit()
    finally:
        await db.close()


async def _org(path, chat, org):
    await _write(path, "UPDATE chats SET org_id = ? WHERE chat_id = ?", (org, chat.chat_id))


async def _texts(path):
    db = await connect(path)
    try:
        rows = await db.execute_fetchall("SELECT params_json FROM vk_operations ORDER BY rowid")
        return [json.loads(row[0])["message"] for row in rows]
    finally:
        await db.close()


async def _invoke(path, workers, chat, command, *, org=2, access=Access.ADMIN, **event_fields):
    event = message(text=command, native_peer_id=chat.native_peer_id, **event_fields)
    claim = await ingest(workers, event)
    parsed = parse_arguments(match_command(command), event, chat)
    history = History(path, clock=workers.clock)
    assert await history.apply(claim, chat, parsed, expected_org=org, access=access) == ()
    return claim, parsed, history


@pytest.mark.parametrize(("raw", "count"), [("", 5), (" 0", 1), (" 999", 20)])
async def test_lastlog_filters_before_limit_and_sorts_ties_by_exact_id(tmp_path, raw, count):
    async with runtime(tmp_path) as (path, workers):
        store = workers.store
        chat = await store.allocate_chat(PEER, "conversation")
        unbound = await store.add_event(chat, verdict="block", now=90)
        await _org(path, chat, 1)
        old_org = await store.add_event(chat, verdict="block", now=90)
        await _org(path, chat, 2)
        other = await ScopedStore.open(path, bot_id=8)
        try:
            same_peer_other_bot = await other.allocate_chat(PEER, "conversation")
            await _org(path, same_peer_other_bot, 2)
            foreign = await other.add_event(same_peer_other_bot, verdict="block", now=90)
        finally:
            await other.close()
        ids = [await store.add_event(
            chat, verdict="allow", rule_id="PRIVATE_RULE", findings=[{"text": "PRIVATE_TEXT"}],
            now=77,
        ) for _ in range(22)]
        claim, parsed, history = await _invoke(path, workers, chat, "/lastlog" + raw)
        assert await history.apply(claim, chat, parsed, expected_org=2, access=Access.ADMIN) == ()
        [answer] = await _texts(path)
        assert answer.startswith("Последние записи модерации\n")
        numbers = [int(line.split()[1]) for line in answer.splitlines() if line.startswith("№ ")]
        assert numbers == ids[-count:][::-1]
        assert all(event_id not in numbers for event_id in (unbound, old_org, foreign))
        assert "PRIVATE" not in answer


@pytest.mark.parametrize(("command", "access", "user_id"), [
    ("/me", Access.ALL, 15),
    ("/me 16", Access.ALL, 16),
    ("/status 16", Access.ADMIN, 16),
])
async def test_status_uses_exact_user_org_and_active_deadlines(
    tmp_path, command, access, user_id,
):
    async with runtime(tmp_path) as (path, workers):
        store = workers.store
        chat = await store.allocate_chat(PEER, "conversation")
        target = UserRef("vk", user_id)
        await _org(path, chat, 1)
        await store.add_warning(chat, target, now=99, reason="OLD_ORG")
        await store.add_punishment(chat, target, "ban", source="manual", effect="emulated", now=99)
        await _org(path, chat, 2)
        await store.add_warning(chat, target, now=80, ttl_seconds=21, reason="PRIVATE_REASON")
        await store.add_warning(chat, target, now=80, ttl_seconds=20)
        revoked = await store.add_warning(chat, target, now=80)
        await store.revoke_warning(chat, revoked, now=90)
        await store.add_warning(chat, UserRef("vk", 115), now=99)
        await store.add_punishment(chat, target, "mute", source="manual", effect="emulated",
                                   now=70, until=101)
        await store.add_punishment(chat, target, "mute", source="manual", effect="emulated",
                                   now=70, until=100)
        await store.add_punishment(chat, target, "ban", source="manual", effect="native", now=90)
        await _write(path, """INSERT INTO seen_users(platform, chat_id, user_id, full_name,
                       first_seen, last_seen) VALUES ('vk', ?, ?, '[id20|Alias]', 61, 70)""",
                     (chat.chat_id, user_id))
        await _invoke(path, workers, chat, command, access=access)
        [answer] = await _texts(path)
        assert "Действующие предупреждения: 1" in answer
        assert "PRIVATE_REASON" not in answer
        if command == "/me":
            assert "Вы в этом чате" in answer
        else:
            assert "［id20|Alias]" in answer
        if command.startswith("/status"):
            assert f"VK ID: {user_id}" in answer
        assert "01.01.1970" in answer and answer.count("запрет писать") == 1
        assert "блокировка" not in answer


@pytest.mark.parametrize("mode", ["org", "peer", "expired", "reply_ttl", "staff", "nickname"])
async def test_history_denies_stale_scope_and_never_uses_an_unverified_nickname(tmp_path, mode):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await _org(path, chat, 2)
        await workers.store.add_warning(chat, UserRef("vk", 16), now=80)
        event = message(text="/status @same" if mode == "nickname" else "/status 16")
        parsed = parse_arguments(match_command(event.text), event, chat)
        if mode == "nickname":
            await _write(path, """INSERT INTO seen_users(platform, chat_id, user_id, username,
                           first_seen, last_seen) VALUES ('vk', ?, 16, 'same', 70, 80)""",
                         (chat.chat_id,))
        claim = await ingest(workers, event)
        if mode == "org":
            await _org(path, chat, 3)
        if mode == "peer":
            chat = replace(chat, native_peer_id=PEER + 1)
        if mode == "expired":
            workers.clock.now = claim.expires_at
        if mode == "reply_ttl":
            workers.clock.now = claim.received_at + REPLY_TTL
            await _write(path, "UPDATE vk_inbox SET claim_expires_at = ?", (workers.clock.now + 1,))
        access = Access.AUDITOR if mode == "staff" else Access.ADMIN
        history = History(path, clock=workers.clock)
        assert await history.apply(claim, chat, parsed, expected_org=2, access=access) == ()
        answers = await _texts(path)
        if mode == "staff":
            assert len(answers) == 1 and "нет прав" in answers[0]
        elif mode == "nickname":
            assert answers == ["Не удалось определить участника в этой беседе."]
        else:
            assert answers == []


async def test_status_pages_use_the_vk_utf16_budget(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await _org(path, chat, 2)
        await _write(path, """WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL
                           SELECT i + 1 FROM n WHERE i < 501)
                           INSERT INTO warnings(platform, chat_id, org_id, user_id, created_at)
                           SELECT 'vk', ?, 2, 15, 80 FROM n""", (chat.chat_id,))
        await _write(path, """WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL
                           SELECT i + 1 FROM n WHERE i < 250)
                           INSERT INTO punishments(platform, chat_id, org_id, user_id, created_at,
                                                   kind, source, effect)
                           SELECT 'vk', ?, 2, 15, 80, 'mute', 'manual', 'emulated' FROM n""",
                     (chat.chat_id,))
        await _invoke(path, workers, chat, "/me", access=Access.ALL)
        pages = await _texts(path)
        assert len(pages) > 1
        assert all(len(page.encode("utf-16-le")) <= 8192 for page in pages)
        assert all("Действующие предупреждения: 501/" in page for page in pages)
        assert sum(page.count("запрет писать") for page in pages) == 250


@pytest.mark.parametrize("org", [None, 2])
async def test_history_delivery_rechecks_org_from_durable_key_after_restart(tmp_path, org):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await _org(path, chat, org)
        await _invoke(path, workers, chat, "/lastlog", org=org)
        claim = await workers.operations.claim(7, ttl_seconds=10, method="messages.send")
        history = History(path, clock=workers.clock)
        assert await history.allows_delivery(claim.operation)
        await _org(path, chat, 3)
        assert not await history.allows_delivery(claim.operation)
        await _org(path, chat, org)
        workers.clock.now = claim.operation.deadline
        assert not await history.allows_delivery(claim.operation)


@pytest.mark.parametrize("actor", [15, 16])
async def test_lastlog_dm_does_not_read_conversation_history(tmp_path, actor):
    async with runtime(tmp_path) as (path, workers):
        dm = await workers.store.allocate_chat(15, "dm")
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await workers.store.add_event(chat, verdict="block", now=90)
        event_id = await workers.store.add_event(dm, verdict="allow", now=80)
        await _invoke(path, workers, dm, "/lastlog", org=None, native_author_id=actor)
        answers = await _texts(path)
        if actor != 15:
            assert answers == []
        else:
            [answer] = answers
            assert f"№ {event_id} ·" in answer
            assert answer.count("№ ") == 1


@pytest.mark.parametrize("rebound", [False, True])
async def test_history_route_and_sender_enforce_org_on_migrated_database(tmp_path, rebound):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        await _org(path, chat, 2)
        await workers.store.add_warning(chat, UserRef("vk", 15), now=99)
        history = History(path, clock=workers.clock)
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.handler = Router(
            workers.store, directory, Moderator(workers.store, directory=directory),
            PortalStore(path, bot_id=7), ButtonRegistry(bot_id=7), history=history,
        )
        claim = await ingest(workers, message(text="/me"))
        await workers.handle(claim)
        assert not await workers.inbox.owns_claim(claim)
        queued = await workers.operations.claim(7, ttl_seconds=5, method="messages.send")
        assert await workers.operations.release_claim(queued)
        workers.history = History(path, clock=workers.clock)
        if rebound:
            await _org(path, chat, 3)
        stop = asyncio.Event()
        workers.client.stop = stop
        finish = workers.operations.finish

        async def signal(*args, **kwargs):
            result = await finish(*args, **kwargs)
            stop.set()
            return result

        workers.operations.finish = signal
        await asyncio.wait_for(workers.send(stop), timeout=1)
        op = await workers.operations.get(7, queued.operation.operation_key)
        if rebound:
            assert op.status is OperationStatus.FAILED
            assert workers.client.calls == []
        else:
            assert op.status is OperationStatus.SUCCEEDED
            [(method, payload)] = workers.client.calls
            assert method == "messages.send"
            assert "Действующие предупреждения: 1" in payload["message"]
