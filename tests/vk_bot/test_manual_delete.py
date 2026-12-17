from __future__ import annotations

import asyncio

import pytest

from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.texts import ru
from app.vk import runner
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import EFFECT_DISABLED
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor
from app.vk.domain.membership import Directory
from app.vk.domain.router import Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.transport.errors import VkApiError, VkUnknownOutcome
from app.vk.transport.events import Quote

from .test_local_modes import pending, sql
from .test_runner import PEER, ingest, message, runtime


@pytest.mark.parametrize("fault", [
    "ok", "command-unknown", "command-denied", "target-unknown", "target-denied", "wrong-author",
    "target-unknown-reconcile",
    "rights-lost", "rebound", "rebound-before-report", "grant", "no-command-cmid", "foreign-peer",
])
async def test_dm_reports_each_confirmed_result(tmp_path, monkeypatch, fault):
    async with runtime(tmp_path) as (path, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        sql(path, "INSERT INTO portal_orgs VALUES (9,17,'old',100,'vk'), (10,17,'new',100,'vk')")
        sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
        deleted = []
        sent = []
        actor_admin = True

        async def call(method, params):
            assert params["peer_id"] == PEER
            if method == "messages.getConversationMembers":
                return {"count": 3, "items": [
                    {"member_id": -7, "is_admin": True},
                    {"member_id": 15, "is_admin": actor_admin},
                    {"member_id": 16, "is_admin": True},  # Explicit cleanup is not a sanction.
                ]}
            if method == "messages.getByConversationMessageId":
                cmid, = params["conversation_message_ids"]
                return {"count": 1, "items": [{
                    "peer_id": PEER, "conversation_message_id": cmid,
                    "from_id": 15 if cmid == 6 or fault == "wrong-author" else 16,
                }]}
            if method == "messages.send":
                assert "forward" not in params
                sent.append(params["message"])
                return 123
            assert method == "messages.delete"
            cmid, = params["cmids"]
            assert params["delete_for_all"] == 1
            deleted.append(cmid)
            item = "target" if cmid == 5 else "command"
            if fault in {f"{item}-unknown", f"{item}-unknown-reconcile"}:
                raise VkUnknownOutcome("fixture")
            if fault == f"{item}-denied":
                raise VkApiError(925)
            return [{"conversation_message_id": cmid, "response": 1}]

        workers.client.call = call
        workers.operations = SQLiteOperations(
            path, clock=workers.clock, on_terminal=runner._update_operation_audit,
        )
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        workers.sanctions = SanctionExecutor(
            workers.client, workers.store, workers.operations, directory=directory,
            capabilities=lambda _: EffectCapabilities(delete_for_all=fault != "grant"),
            clock=workers.clock,
        )
        workers.handler = Router(
            workers.store, directory, None, None, ButtonRegistry(bot_id=7),
            manual_sanctions=ManualSanctions(
                path, directory, workers.sanctions, clock=workers.clock,
            ),
        )
        reply = Quote(16, "original", PEER + int(fault == "foreign-peer"), 5)
        cmd = message(text="/dm", cmid=None if fault == "no-command-cmid" else 6, reply=reply)
        claim = await ingest(workers, cmd)
        await workers.handle(claim)
        await workers.handle(claim)
        if fault in {"grant", "foreign-peer"}:
            assert not sql(path, "SELECT 1 FROM vk_operations WHERE method='messages.delete'")
            response = pending(path)[0][2]["message"]
            assert response == (EFFECT_DISABLED if fault == "grant" else ru.MANUAL_DM_NEEDS_REPLY)
            return
        if fault == "rights-lost":
            actor_admin = False
        elif fault == "rebound":
            sql(path, "UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))

        async def end_on_idle(stop, _delay):
            stop.set()

        monkeypatch.setattr(runner, "_pause", end_on_idle)
        await asyncio.wait_for(workers.dispatch_sanctions(asyncio.Event()), timeout=3)
        if fault == "target-unknown-reconcile":
            (key,), = sql(path, "SELECT operation_key FROM vk_operations WHERE status='unknown'")
            assert await workers.operations.reconcile(7, key, outcome=OperationStatus.SUCCEEDED)
            assert not sql(path, "SELECT 1 FROM vk_operations WHERE method='messages.delete' "
                                 "AND status='queued'")
        if fault == "rebound-before-report":
            sql(path, "UPDATE chats SET org_id=10 WHERE chat_id=?", (chat.chat_id,))
        await asyncio.wait_for(workers.send(asyncio.Event()), timeout=3)
        if fault in {"rights-lost", "rebound", "wrong-author"}:
            assert deleted == []
        elif fault.startswith("target-unknown") or fault in {"target-denied", "no-command-cmid"}:
            assert deleted == [5]
        else:
            assert deleted == [5, 6]
        if fault.startswith("rebound"):
            assert not sent
            return
        text, = sent
        expected = {
            "target-unknown": "Не удалось подтвердить удаление сообщения из ответа.",
            "target-unknown-reconcile": "Не удалось подтвердить удаление сообщения из ответа.",
            "command-unknown": "Удаление команды не подтверждено.",
            "command-denied": "Команда не удалена ботом.",
            "no-command-cmid": "Удаление команды не подтверждено.",
            "ok": "Команда тоже удалена.",
        }.get(fault, "Бот не удалил сообщение из ответа.")
        assert expected in text
