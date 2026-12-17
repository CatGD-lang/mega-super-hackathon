import asyncio
import sqlite3
from dataclasses import replace

import pytest

from app.analysis.base import ActionHint, Category, Finding, Severity, VerdictAction, aggregate
from app.db.database import connect, init_db
from app.db.vk_storage.ingress import SQLiteInbox
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.services.strikes import Punishment
from app.vk.domain.effects import (
    EffectCapabilities,
    EffectStatus,
    SanctionExecutor,
    update_sanction_audit,
)
from app.vk.domain.membership import Directory as VkDirectory
from app.vk.domain.membership import Guard, Member
from app.vk.domain.moderation import Moderator
from app.vk.transport.errors import VkTransientApiError
from app.vk.transport.events import Delivery, IncomingEdit, IncomingMessage, MediaRef
from app.vk.transport.inbox import CommitResult, PollCommit

PEER = 2_000_000_042
ACTOR = UserRef("vk", 18)
NOW = 1000
MESSAGE = IncomingMessage(bot_id=101, native_peer_id=PEER, native_author_id=18, cmid=7,
                          text="example")
BLOCK = Finding("rule", "rule", Category.SPAM, Severity.CRITICAL, 80,
                ActionHint.CONTRIBUTE, "fake")
HELP = Finding("help", "help", Category.SELF_HARM, Severity.HIGH, 60,
               ActionHint.REVIEW_NO_PUNISH, "fake", sensitive=True)


class Analyzer:
    def __init__(self, *findings, degraded=False):
        self.calls = []
        self.result = replace(aggregate(findings), degraded=degraded)

    async def analyze(self, context):
        self.calls.append(context)
        return self.result


class Directory:
    def __init__(self, status=False):
        self.status = status

    async def member(self, chat, user):
        return Member(user.user_id, self.status, self.status, False)

    async def guard_target(self, chat, user):
        return Guard.ALLOWED if self.status is False else Guard.DENIED


@pytest.fixture
async def setup(tmp_path):
    path = tmp_path / "vk.db"
    conn = await connect(path)
    store = None
    try:
        await init_db(conn)
        store = await ScopedStore.open(path, bot_id=101)
        chat = await store.allocate_chat(PEER, "conversation")
        await conn.execute(
            "INSERT INTO portal_orgs(id, owner_telegram_id, name, created_at) "
            "VALUES (1, 1, 'x', 1)",
        )
        await conn.execute(
            "UPDATE chats SET org_id = 1, enabled = 1, mode = 'auto' WHERE chat_id = ?",
            (chat.chat_id,),
        )
        await conn.commit()
        yield store, chat
    finally:
        if store is not None:
            await store.close()
        await conn.close()


async def test_allow_and_admin_exclusion_precede_analysis(setup):
    store, chat = setup
    manager = Analyzer()
    directory = Directory(status=True)
    moderator = Moderator(store, manager, directory=directory)
    assert (await moderator.handle(MESSAGE, chat, delivery_key="one")).skipped == "chat_admin"
    assert not manager.calls
    directory.status = False
    msg = replace(MESSAGE, media_refs=(MediaRef("link", url="https://example.test"),))
    outcome = await moderator.handle(msg, chat, delivery_key="two")
    assert outcome.verdict.action is VerdictAction.ALLOW
    assert (manager.calls[0].text, manager.calls[0].urls) == ("example", ("https://example.test",))
    assert not await store.recent_events(chat)


@pytest.mark.parametrize("reason", ["review", "missing_membership", "degraded", "help", "no_cmid"])
async def test_review_waits_without_mutation_or_warning(setup, reason):
    store, chat = setup
    fake = Analyzer(BLOCK)
    directory = Directory()
    if reason == "review":
        await store.update_chat(chat, mode="review")
    if reason == "missing_membership":
        directory.status = None
    if reason == "degraded":
        fake = Analyzer(replace(BLOCK, force_action="block"), degraded=True)
    if reason == "help":
        fake = Analyzer(replace(BLOCK, force_action="block"), HELP)
    moderator = Moderator(store, fake, directory=directory, clock=lambda: NOW)
    message = replace(MESSAGE, cmid=None) if reason == "no_cmid" else MESSAGE
    outcome = await moderator.handle(message, chat, delivery_key="one", first_observed=True)
    assert outcome.verdict.action is VerdictAction.REVIEW
    assert outcome.plan.help_notice is (reason == "help")
    assert outcome.event_id
    assert bool(outcome.review_event_id) is (reason != "help")
    assert not outcome.warning_recorded and outcome.delete is None
    assert not await store.count_warnings(chat, ACTOR, now=NOW)
    if reason == "help":
        assert await store.get_incident_text(chat, outcome.event_id, now=NOW) is None


async def test_strike_ttl_escalation_and_duplicates(setup):
    store, chat = setup
    await store.update_chat(chat, max_warnings=2, limit_action="kick")
    moderator = Moderator(store, Analyzer(BLOCK), directory=Directory(), warn_ttl=60,
                          clock=lambda: NOW)
    first = await moderator.handle(MESSAGE, chat, delivery_key="one")
    assert first.warning_recorded and first.delete.status is EffectStatus.UNSUPPORTED
    assert (await store.get_event(chat, first.event_id)).action == "none"
    assert (await moderator.handle(MESSAGE, chat, delivery_key="one")).skipped == "delivery_replay"
    again = await moderator.handle(replace(MESSAGE, cmid=8), chat, delivery_key="two")
    assert again.skipped == "duplicate" and not again.warning_recorded
    assert await store.count_warnings(chat, ACTOR, now=NOW) == 1
    second = await moderator.handle(replace(MESSAGE, cmid=9, text="different"), chat,
                                    delivery_key="three")
    assert second.warning_recorded and second.plan.strike.punishment is Punishment.KICK
    assert second.escalation is EffectStatus.UNSUPPORTED
    assert await store.count_warnings(chat, ACTOR, now=NOW) == 2
    assert await store.count_warnings(chat, ACTOR, now=NOW + 61) == 0


async def test_whitelist_force_immunity_and_no_edit_effects(setup):
    store, chat = setup
    await store.add_whitelist(chat, ACTOR)
    fake = Analyzer(BLOCK)
    moderator = Moderator(store, fake, directory=Directory(), clock=lambda: NOW)
    assert (await moderator.handle(MESSAGE, chat, delivery_key="one")).skipped == "whitelisted"
    fake.result = aggregate((replace(BLOCK, force_action="block"),))
    await store.grant_immunity(chat, ACTOR, until=NOW + 10, now=NOW)
    result = await moderator.handle(replace(MESSAGE, cmid=8), chat, delivery_key="two")
    assert result.review_event_id and not result.warning_recorded and result.delete is None
    edit = IncomingEdit(bot_id=101, native_peer_id=PEER, native_author_id=18, cmid=8)
    assert (await moderator.handle(edit, chat, delivery_key="edit")).skipped == "unsupported_event"


async def test_T18_analyzer_dedup_does_not_cross_org_rebind(setup, tmp_path):
    store, chat = setup
    moderator = Moderator(store, Analyzer(BLOCK), directory=Directory(), clock=lambda: NOW)
    first = await moderator.handle(MESSAGE, chat, delivery_key="before")
    assert first.warning_recorded
    conn = await connect(tmp_path / "vk.db")
    try:
        await conn.execute(
            "INSERT INTO portal_orgs(id, owner_telegram_id, name, created_at) "
            "VALUES (2, 2, 'y', 1)",
        )
        await conn.execute("UPDATE chats SET org_id = 2 WHERE chat_id = ?", (chat.chat_id,))
        await conn.commit()
    finally:
        await conn.close()
    second = await moderator.handle(replace(MESSAGE, cmid=8), chat, delivery_key="after")
    assert second.warning_recorded
    assert await store.get_event(chat, first.event_id) is None
    event, = await store.recent_events(chat)
    assert event.id == second.event_id


async def test_first_observation_requires_trust_and_does_not_add_a_strike(setup):
    store, chat = setup
    await store.update_chat(chat, first_message_action="block")
    moderator = Moderator(store, Analyzer(), directory=Directory(), clock=lambda: NOW)
    first = await moderator.handle(MESSAGE, chat, delivery_key="one")
    assert first.verdict.action is VerdictAction.ALLOW
    result = await moderator.handle(replace(MESSAGE, cmid=8, text="different"), chat,
                                    delivery_key="two", first_observed=True)
    assert result.verdict.action is VerdictAction.BLOCK
    assert result.delete.status is EffectStatus.UNSUPPORTED and not result.warning_recorded


async def test_preview_uses_scoped_stopwords_and_does_not_record(setup):
    store, chat = setup
    peer = await store.allocate_chat(PEER + 1, "conversation")
    await store.set_filter(chat, "stopwords", options={"words": ["example"], "score": 90})
    moderator = Moderator(store, Analyzer())
    assert (await moderator.preview("example", chat=chat)).action is VerdictAction.BLOCK
    assert (await moderator.preview("example", chat=peer)).action is VerdictAction.ALLOW
    assert not await store.recent_events(chat)


@pytest.mark.parametrize("crash_after_commit", [True, False])
async def test_moderation_records_are_fenced_across_restart(setup, tmp_path, crash_after_commit):
    store, chat = setup
    now = float(NOW)

    def clock():
        return now

    path = tmp_path / "vk.db"
    inbox = SQLiteInbox(path, clock=clock)
    records = ModerationRecords(path, clock=clock)
    lease = await inbox.acquire(chat.bot_id, ttl_seconds=100)
    cursor = (await inbox.poll_state(lease)).cursor
    delivery = Delivery("delivery", PEER, MESSAGE)
    assert await inbox.commit(lease, PollCommit(cursor, "1", (delivery,))) is CommitResult.COMMITTED
    old_claim = await inbox.claim(chat.bot_id, ttl_seconds=5)

    def restart():
        return Moderator(store, Analyzer(BLOCK), directory=Directory(), records=records,
                         clock=clock)

    async def handle(claim):
        return await restart().handle(
            claim.event, chat, delivery_key=claim.delivery_key, claim=claim,
        )

    if crash_after_commit:
        assert (await handle(old_claim)).warning_recorded
    now += 6
    assert (await handle(old_claim)).skipped == "fenced"
    new_claim = await inbox.claim(chat.bot_id, ttl_seconds=5)
    if crash_after_commit:
        assert new_claim is None
    else:
        assert new_claim is not None and (await handle(new_claim)).warning_recorded
    events = await store.recent_events(chat)
    assert len(events) == await store.count_warnings(chat, ACTOR, now=int(now)) == 1
    assert await store.get_incident_text(chat, events[0].id, now=int(now)) == MESSAGE.text


async def test_first_observed_is_scoped_and_committed_with_review(setup, tmp_path):
    store, chat = setup
    await store.update_chat(chat, mode="review", first_message_action="review")
    peer2 = await store.allocate_chat(PEER + 1, "conversation")
    path = tmp_path / "vk.db"
    inbox = SQLiteInbox(path, clock=lambda: NOW)
    records = ModerationRecords(path, clock=lambda: NOW)
    lease = await inbox.acquire(chat.bot_id, ttl_seconds=100)
    cursor = (await inbox.poll_state(lease)).cursor
    next_message = replace(MESSAGE, cmid=8, text="later")
    foreign_peer = replace(MESSAGE, native_peer_id=PEER + 1)
    assert await inbox.commit(lease, PollCommit(cursor, "1", (
        Delivery("one", PEER, MESSAGE), Delivery("two", PEER, next_message),
        Delivery("three", PEER + 1, foreign_peer),
    ))) is CommitResult.COMMITTED

    moderator = Moderator(store, Analyzer(), directory=Directory(), records=records)
    first = await inbox.claim(chat.bot_id, ttl_seconds=10)
    assert await records.first_observed(first, chat)
    result = await moderator.handle(first.event, chat, delivery_key=first.delivery_key, claim=first)
    assert result.review_event_id and not result.warning_recorded
    assert await store.get_user(chat, ACTOR) is not None
    assert not await inbox.owns_claim(first)
    second = await inbox.claim(chat.bot_id, ttl_seconds=10)
    assert not await records.first_observed(second, chat)
    assert not await records.observe(second, peer2, complete=True)
    assert await records.observe(second, chat, complete=True)
    third = await inbox.claim(chat.bot_id, ttl_seconds=10)
    assert await records.first_observed(third, peer2)


@pytest.mark.parametrize("outcome", [
    "ok", "crash", "expiry", "rollback", "scope_race", "mute", "unmuted", "reconciled",
    "retry_exhaustion",
])
async def test_fenced_delete_is_recovered_and_audited(setup, tmp_path, outcome):
    store, chat = setup
    now = float(NOW)

    def clock():
        return now

    path = tmp_path / "vk.db"
    inbox = SQLiteInbox(path, clock=clock)
    operations = SQLiteOperations(path, clock=clock, on_terminal=update_sanction_audit)
    records = ModerationRecords(path, clock=clock)
    lease = await inbox.acquire(chat.bot_id, ttl_seconds=100)
    cursor = (await inbox.poll_state(lease)).cursor
    delivery = Delivery("unlogged-delivery", PEER, MESSAGE)
    assert await inbox.commit(lease, PollCommit(cursor, "1", (delivery,))) is CommitResult.COMMITTED
    inbound = await inbox.claim(chat.bot_id, ttl_seconds=5)
    writes = []

    class Client:
        async def call(self, method, params):
            if method == "messages.getConversationMembers":
                return {"count": 2, "items": [
                    {"member_id": -chat.bot_id, "is_admin": True},
                    {"member_id": ACTOR.user_id, "is_admin": False, "is_owner": False},
                ]}
            if method == "messages.getByConversationMessageId":
                return {"count": 1, "items": [{
                    "peer_id": PEER, "conversation_message_id": MESSAGE.cmid,
                    "from_id": ACTOR.user_id,
                }]}
            writes.append((method, params))
            if outcome in {"crash", "reconciled"}:
                raise asyncio.CancelledError
            if outcome == "retry_exhaustion":
                raise VkTransientApiError(6)
            return [{"conversation_message_id": MESSAGE.cmid, "response": 1}]

    def executor():
        client = Client()
        return SanctionExecutor(
            client, store, operations, clock=clock,
            directory=VkDirectory(client, store, clock=clock),
            capabilities=lambda ref: EffectCapabilities(
                delete_for_all=ref == chat, full_message_stream=ref == chat,
            ),
        )

    local_mute = outcome in {"mute", "unmuted"}
    if local_mute:
        await store.update_chat(chat, mode="off")
        await records._run(lambda conn, _: conn.execute(
            """INSERT INTO punishments(platform, chat_id, org_id, user_id, kind, source, effect,
                                       created_at)
               VALUES ('vk', ?, 1, ?, 'mute', 'manual', 'emulated', 1)""",
            (chat.chat_id, ACTOR.user_id),
        ))
    moderator = Moderator(store, Analyzer(*(() if local_mute else (BLOCK,))),
                          directory=Directory(), records=records,
                          executor=executor(), clock=clock)

    async def analyze():
        return await moderator.handle(inbound.event, chat, delivery_key=inbound.delivery_key,
                                      claim=inbound)

    if outcome == "rollback":
        await records._run(lambda conn, _: conn.execute(
            "CREATE TRIGGER bad_intent BEFORE INSERT ON vk_operations "
            "BEGIN SELECT RAISE(ABORT, 'fixture'); END",
        ))
        with pytest.raises(sqlite3.IntegrityError, match="fixture"):
            await analyze()
        assert await inbox.owns_claim(inbound)
        assert await store.recent_events(chat) == []
        assert not await store.count_warnings(chat, ACTOR, now=NOW)
        return

    result = await analyze()
    assert result.delete.status is EffectStatus.QUEUED
    key = result.delete.intent.key
    assert delivery.delivery_key not in key
    assert not await inbox.owns_claim(inbound)
    base = "mute:delete" if local_mute else "auto:delete"
    assert (await store.get_event(chat, result.event_id)).action == f"{base}_pending"
    restarted = executor()
    pending = await operations.claim(chat.bot_id, ttl_seconds=5, method="messages.delete")
    if outcome in {"crash", "reconciled"}:
        with pytest.raises(asyncio.CancelledError):
            await restarted.dispatch_claim(pending)
        now += 6
        await operations.reap(chat.bot_id)
        assert (await operations.get(chat.bot_id, key)).status is OperationStatus.UNKNOWN
        if outcome == "reconciled":
            await operations.reconcile(chat.bot_id, key, outcome=OperationStatus.SUCCEEDED)
    elif outcome == "expiry":
        now = pending.operation.deadline
        await operations.reap(chat.bot_id)
    elif outcome == "retry_exhaustion":
        attempts = pending.operation.max_attempts
        for attempt in range(attempts):
            assert pending is not None
            await restarted.dispatch_claim(pending)
            op = await operations.get(chat.bot_id, key)
            if attempt + 1 < attempts:
                assert op.status is OperationStatus.QUEUED
                now = op.not_before
                pending = await operations.claim(chat.bot_id, ttl_seconds=5)
        assert len(writes) == attempts
    else:
        if outcome == "unmuted":
            await records._run(lambda conn, _: conn.execute(
                "UPDATE punishments SET revoked_at = ? WHERE chat_id = ? AND platform = 'vk'",
                (int(now), chat.chat_id),
            ))
        if outcome == "scope_race":
            begin = operations.begin_dispatch

            async def begin_after_rebind(claim, **kwargs):
                await records._run(lambda conn, _: conn.execute(
                    "UPDATE chats SET org_id = NULL WHERE chat_id = ?", (chat.chat_id,),
                ))
                return await begin(claim, **kwargs)

            operations.begin_dispatch = begin_after_rebind
        await restarted.dispatch_claim(pending)

    status, action = {
        "ok": (OperationStatus.SUCCEEDED, "auto:delete"),
        "crash": (OperationStatus.UNKNOWN, "auto:delete_unknown"),
        "expiry": (OperationStatus.FAILED, "auto:delete_failed"),
        "scope_race": (OperationStatus.FAILED, "auto:delete_failed"),
        "mute": (OperationStatus.SUCCEEDED, "mute:delete"),
        "unmuted": (OperationStatus.FAILED, "mute:delete_failed"),
        "reconciled": (OperationStatus.SUCCEEDED, "auto:delete"),
        "retry_exhaustion": (OperationStatus.FAILED, "auto:delete_failed"),
    }[outcome]
    assert (await operations.get(chat.bot_id, key)).status is status
    assert await operations.claim(chat.bot_id, ttl_seconds=5, method="messages.delete") is None
    if outcome != "retry_exhaustion":
        assert len(writes) == int(outcome in {"ok", "crash", "mute", "reconciled"})
    assert await records._run(lambda conn, _: conn.execute(
        "SELECT action FROM events WHERE id = ?", (result.event_id,),
    ).fetchone()[0], write=False) == action
