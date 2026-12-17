"""The strike is durable even when its optional limit effect cannot be confirmed."""

import json

import pytest

from app.db.database import connect
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import SQLiteOperations
from app.db.vk_storage.review import ReviewRecords
from app.db.vk_storage.scoped import MessageRef, UserRef
from app.vk.domain.commands import SanctionArgs, TargetArgs
from app.vk.domain.effects import (
    EffectCapabilities,
    EffectStatus,
    SanctionExecutor,
    SanctionIntent,
    update_sanction_audit,
)
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.review import Reviews
from app.vk.domain.warnings import Warnings
from app.vk.transport.events import ButtonPress, ClientCapabilities

from .test_moderation import BLOCK, Analyzer
from .test_runner import PEER, ingest, message, runtime, send_one

ACTOR = UserRef("vk", 15)
TARGET = UserRef("vk", 16)


@pytest.mark.parametrize("entry,outcome", [
    ("manual", "success"), ("review", "success"), ("auto", "success"),
    ("review", "unknown"), ("manual", "lost_rights"), ("auto", "lost_rights"),
    ("manual", "unwarn"),
    ("manual", "rebind"), ("manual", "no_grant"), ("manual", "mute"),
    ("auto", "ban"), ("auto", "ban_unknown"),
])
async def test_warning_limit_is_shared_and_fenced(tmp_path, entry, outcome):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        db = await connect(path)
        try:
            await db.execute("INSERT INTO portal_orgs VALUES (9, 15, 'org', 100, 'vk')")
            await db.execute("UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
            await db.commit()
            kind = ("mute" if outcome == "mute" else "ban" if outcome.startswith("ban")
                    else "kick")
            await workers.store.update_chat(
                chat, mode="auto", max_warnings=1, limit_action=kind, limit_duration=120,
            )
            writes = []
            member_admin = True
            original_call = workers.client.call

            async def call(method, params):
                if method == "messages.getConversationMembers":
                    assert params["peer_id"] == PEER
                    return {"count": 3, "items": [
                        {"member_id": -7, "is_admin": member_admin},
                        {"member_id": ACTOR.user_id, "is_admin": True},
                        {"member_id": TARGET.user_id, "is_admin": False, "is_owner": False,
                         "can_kick": True},
                    ]}
                if method == "messages.removeChatUser":
                    writes.append(params)
                    return {} if "unknown" in outcome else 1
                assert method in {"messages.send", "messages.sendMessageEventAnswer"}
                return await original_call(method, params)

            workers.client.call = call
            workers.operations = SQLiteOperations(
                path, clock=workers.clock, on_terminal=update_sanction_audit,
            )
            directory = Directory(workers.client, workers.store, clock=workers.clock)
            grants = EffectCapabilities(
                kick=outcome != "no_grant", full_message_stream=True, verified_join_stream=True,
                delete_for_all=outcome == "mute",
            )
            executor = SanctionExecutor(
                workers.client, workers.store, workers.operations, directory=directory,
                capabilities=lambda ref: grants if ref == chat else EffectCapabilities(),
                clock=workers.clock,
            )
            warnings = Warnings(path, directory, executor=executor, clock=workers.clock)
            event = message(native_author_id=TARGET.user_id, capabilities=ClientCapabilities(
                True, True, ("callback",),
            ))
            if entry == "manual":
                claim = await ingest(workers, message(text="/warn 16"))
                assert await warnings.apply(claim, chat, SanctionArgs(TARGET), expected_org=9) == ()
            elif entry == "review":
                event_id = await workers.store.add_event(
                    chat, user=TARGET, message=MessageRef(chat, 5), verdict="review",
                    action="review", now=100,
                )
                reviews = Reviews(
                    workers.store, directory, ReviewRecords(path, clock=workers.clock),
                    peers=frozenset({PEER}), executor=executor,
                )
                notice = await reviews.notice(event, chat, event_id)
                assert notice.menu.bind(6)
                options = [button["action"] for row in json.loads(notice.menu.keyboard)["buttons"]
                           for button in row]
                payload = next(item["payload"] for item in options
                               if "Предупредить" in item["label"])
                claim = await ingest(workers, ButtonPress(
                    bot_id=7, native_peer_id=PEER, native_author_id=ACTOR.user_id, cmid=6,
                    payload_json=payload, event_id="strike-button",
                ))
                choice = await reviews.buttons.resolve(claim.event)
                assert choice is not None and await reviews.apply(claim, chat, choice)
                assert (await workers.store.get_event(chat, event_id)).action == "manual:warn"
            else:
                claim = await ingest(workers, event)
                moderator = Moderator(
                    workers.store, Analyzer(BLOCK), directory=directory, executor=executor,
                    clock=workers.clock, records=ModerationRecords(path, clock=workers.clock),
                )
                result = await moderator.handle(
                    claim.event, chat, delivery_key=claim.delivery_key, claim=claim,
                )
                assert result.warning_recorded and result.escalation is EffectStatus.QUEUED

            assert not writes and not await workers.inbox.owns_claim(claim)
            if entry != "auto":
                _, reply = await send_one(workers, 701)
                expected = {"no_grant": "применён только варн", "mute": "права VK не изменены"}
                assert expected.get(outcome, "результат ещё не подтверждён") in reply["message"]

            async def active_warnings():
                return await workers.store.count_warnings(chat, TARGET, now=int(workers.clock()))

            if outcome in {"no_grant", "mute"}:
                assert await workers.operations.claim(7, ttl_seconds=5) is None
                assert await active_warnings() == (outcome == "no_grant")
                sanctions = await workers.store.active_punishments(chat, TARGET, kinds=("mute",),
                                                                  now=100)
                assert [p.until for p in sanctions] == ([220] if outcome == "mute" else [])
                return

            pending = await workers.operations.claim(7, ttl_seconds=5,
                                                     method="messages.removeChatUser")
            assert pending is not None and await active_warnings() == 1
            intent = SanctionIntent.recover(pending.operation)
            assert intent is not None and intent.warning_id and intent.target == TARGET
            if outcome == "success":
                await workers.store.add_warning(chat, TARGET, reason="newer", now=100)
            if outcome == "lost_rights":
                member_admin = False
            elif outcome == "unwarn":
                revoke = await ingest(workers, message(text="/unwarn 16", cmid=7), "revoke")
                await warnings.apply(revoke, chat, TargetArgs(TARGET), expected_org=9)
            elif outcome == "rebind":
                await db.execute("UPDATE chats SET org_id=NULL WHERE chat_id=?", (chat.chat_id,))
                await db.commit()
            status = (await executor.dispatch_claim(pending)).status
            expected = (EffectStatus.UNKNOWN if "unknown" in outcome else EffectStatus.APPLIED
                        if outcome in {"success", "ban"} else EffectStatus.DENIED)
            assert status is expected
            assert len(writes) == (expected is not EffectStatus.DENIED)
            if outcome == "lost_rights":
                settings = await workers.store.get_chat(chat)
                assert settings is not None and settings.enabled and settings.org_id == 9
            if outcome != "rebind":
                assert await active_warnings() == (outcome != "unwarn")
            bans = await workers.store.active_punishments(chat, TARGET, kinds=("ban",), now=100)
            assert [p.until for p in bans] == ([220] if outcome == "ban" else [])
        finally:
            await db.close()
