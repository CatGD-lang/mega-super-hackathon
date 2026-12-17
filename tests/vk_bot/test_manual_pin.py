import asyncio
from dataclasses import replace

import pytest

from app.db.vk_storage.operations import SQLiteOperations
from app.texts import ru
from app.vk import runner
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import EFFECT_DISABLED
from app.vk.domain.effects import EffectCapabilities, EffectStatus, SanctionExecutor, SanctionIntent
from app.vk.domain.membership import Directory
from app.vk.domain.presentation import template
from app.vk.domain.router import Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.transport.errors import VkUnknownOutcome
from app.vk.transport.events import Quote

from .test_local_modes import pending, sql
from .test_runner import PEER, ingest, message, runtime


@pytest.mark.parametrize(("command", "fault", "status"), [
    ("/pin", None, "succeeded"), ("/нзакреп", None, "succeeded"),
    ("/pin", "legacy-wire", "succeeded"),
    ("/pin", "different-intent", "succeeded"),
    ("/npin", "timeout", "unknown"), ("/закреп", "wrong-result", "unknown"),
    ("/pin", "wrong-author", "failed"), ("/pin", "rights-lost", "failed"),
    ("/pin", "rebind", "failed"), ("/pin", "revoke-grant", "failed"),
    ("/pin", "other-org-grant", None), ("/pin", "no-reply", None),
    ("/unpin", None, None), ("/unpin", "foreign-reply", None),
    ("/unpin", "no-reply", "succeeded"), ("/unpin", "pin-only", None),
    ("/unpin", "unpin-timeout", "unknown"),
    ("/открепвсе", "no-reply", None),
])
async def test_manual_pin_uses_exact_scoped_target(tmp_path, monkeypatch, command, fault, status):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        sql(path, "INSERT INTO portal_orgs VALUES (9,17,'old',100,'vk'), (10,17,'new',100,'vk')")
        sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
        mutations = []
        granted_org = 10 if fault == "other-org-grant" else 9
        admin = True

        async def call(method, params):
            assert params["peer_id"] == PEER
            if method == "messages.getConversationMembers":
                return {"count": 3, "items": [
                    {"member_id": -7, "is_admin": True},
                    {"member_id": 15, "is_admin": admin},
                    {"member_id": 16, "is_admin": True},
                ]}
            if method == "messages.getByConversationMessageId":
                assert params["conversation_message_ids"] == [5]
                return {"count": 1, "items": [{
                    "peer_id": PEER, "conversation_message_id": 5,
                    "from_id": 17 if fault == "wrong-author" else 16,
                }]}
            if command == "/unpin":
                assert (method, params) == ("messages.unpin", {"peer_id": PEER})
                mutations.append(params)
                if fault == "unpin-timeout":
                    raise VkUnknownOutcome("fixture")
                return 1
            assert method == "messages.pin"
            assert params == {"peer_id": PEER, "conversation_message_id": 5}
            mutations.append(params)
            if fault == "timeout":
                raise VkUnknownOutcome("fixture")
            return {"peer_id": PEER + int(fault == "wrong-result"),
                    "conversation_message_id": 5, "from_id": 16}

        workers.client.call = call
        workers.operations = SQLiteOperations(
            path, clock=workers.clock, on_terminal=runner._update_operation_audit,
        )
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.sanctions = SanctionExecutor(
            workers.client, workers.store, workers.operations, directory=directory,
            capabilities=lambda _: EffectCapabilities(
                pin=True, unpin=fault != "pin-only", pin_org_id=granted_org,
            ),
            clock=workers.clock,
        )
        workers.handler = Router(
            workers.store, directory, None, None, ButtonRegistry(bot_id=7),
            manual_sanctions=ManualSanctions(
                path, directory, workers.sanctions, clock=workers.clock,
            ),
        )
        reply = None if fault in {"no-reply", "pin-only", "unpin-timeout"} else Quote(
            16, "original", PEER + int(fault == "foreign-reply"), 5,
        )
        claim = await ingest(workers, message(text=command, cmid=6, reply=reply))
        await workers.handle(claim)
        await workers.handle(claim)
        if status is None:
            assert not sql(path, "SELECT 1 FROM vk_operations WHERE method<>'messages.send'")
            text = pending(path)[0][2]["message"]
            if fault in {"other-org-grant", "pin-only"}:
                assert text == EFFECT_DISABLED
            elif command == "/pin":
                assert text == template(ru.PIN_NEED_REPLY)
            elif fault == "foreign-reply":
                assert "/unpin" in text
            else:
                assert "VK API не позволяет" in text
            return
        assert not sql(path, "SELECT 1 FROM vk_operations WHERE method='messages.send'")
        if fault == "legacy-wire":
            sql(path, "UPDATE vk_operations SET params_json = ? WHERE method = 'messages.pin'",
                (f'{{"peer_id":{PEER},"cmid":5}}',))
        if fault == "different-intent":
            claimed = await workers.operations.claim(7, ttl_seconds=5, method="messages.pin")
            assert claimed is not None
            intent = SanctionIntent.recover(claimed.operation)
            assert intent is not None and intent.audit is not None
            wrong = replace(intent, audit=(intent.audit[0] + 1, "manual_pin"))
            assert (await workers.sanctions.dispatch_claim(claimed, wrong)).status is (
                EffectStatus.DENIED
            )
            assert mutations == []
            assert not sql(path, "SELECT 1 FROM vk_operations WHERE method='messages.send'")
            assert await workers.operations.release_claim(claimed)
        if fault == "rights-lost":
            admin = False
        elif fault == "rebind":
            sql(path, "UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
        elif fault == "revoke-grant":
            granted_org = None

        async def end_on_idle(stop, _delay):
            stop.set()

        monkeypatch.setattr(runner, "_pause", end_on_idle)
        for _ in range(2):
            await asyncio.wait_for(workers.dispatch_sanctions(asyncio.Event()), timeout=3)
        assert len(mutations) == int(status in {"succeeded", "unknown"})
        name = "unpin" if command == "/unpin" else "pin"
        rows = sql(path, "SELECT status FROM vk_operations WHERE method=?", (f"messages.{name}",))
        assert rows == [(status,)]
        tag = f"manual:{name}" + ("" if status == "succeeded" else f"_{status}")
        target = (15, None) if name == "unpin" else (16, 5)
        assert sql(path, "SELECT org_id,user_id,message_id,action FROM events") == [
            (9, *target, tag),
        ]
        if fault == "rebind":
            assert not pending(path)
            return
        (_, _, params), = pending(path)
        if status == "succeeded":
            assert ("Сообщение закреплено" if name == "pin" else template(ru.UNPIN_LAST_DONE)) in (
                params["message"]
            )
        elif status == "unknown":
            assert "не подтвердил результат" in params["message"]
        else:
            assert params["message"] == template(ru.PIN_FAILED)
