import asyncio

import pytest

from app.db.vk_storage.operations import SQLiteOperations
from app.vk import runner
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import UNAVAILABLE
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor
from app.vk.domain.membership import Directory
from app.vk.domain.router import Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.transport.errors import VkUnknownOutcome
from app.vk.transport.events import Quote

from .test_local_modes import pending, sql
from .test_runner import PEER, ingest, message, runtime


@pytest.mark.parametrize(("command", "fault", "status"), [
    ("/pin", None, "succeeded"), ("/нзакреп", None, "succeeded"),
    ("/npin", "timeout", "unknown"), ("/закреп", "wrong-result", "unknown"),
    ("/pin", "wrong-author", "failed"), ("/pin", "rights-lost", "failed"),
    ("/pin", "rebind", "failed"), ("/pin", "revoke-grant", "failed"),
    ("/pin", "other-org-grant", None), ("/pin", "no-reply", None),
    ("/unpin", None, None), ("/unpin", "no-reply", None),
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
            assert method == "messages.pin"
            assert params == {"peer_id": PEER, "cmid": 5}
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
            capabilities=lambda _: EffectCapabilities(pin=True, pin_org_id=granted_org),
            clock=workers.clock,
        )
        workers.handler = Router(
            workers.store, directory, None, None, ButtonRegistry(bot_id=7),
            manual_sanctions=ManualSanctions(
                path, directory, workers.sanctions, clock=workers.clock,
            ),
        )
        reply = None if fault == "no-reply" else Quote(16, "original", PEER, 5)
        claim = await ingest(workers, message(text=command, cmid=6, reply=reply))
        await workers.handle(claim)
        await workers.handle(claim)
        text = pending(path)[0][2]["message"]
        if status is None:
            assert not sql(path, "SELECT 1 FROM vk_operations WHERE method<>'messages.send'")
            if fault == "other-org-grant":
                assert text == UNAVAILABLE
            elif command == "/pin":
                assert "/pin" in text
            else:
                assert "Снятие закрепа недоступно" in text
            return
        assert "Результат ещё не подтверждён" in text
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
        assert sql(path, "SELECT status FROM vk_operations WHERE method='messages.pin'") == [
            (status,),
        ]
        tag = "manual:pin" if status == "succeeded" else f"manual:pin_{status}"
        assert sql(path, "SELECT org_id,user_id,message_id,action FROM events") == [(9, 16, 5, tag)]
