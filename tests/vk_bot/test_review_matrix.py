"""Golden VK callback/presentation cases for VK_PLAN.md K01–K10 and B01–B10."""

import json
import sqlite3
from dataclasses import replace

import aiosqlite
import pytest

from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.db.vk_storage.review import ReviewRecords
from app.db.vk_storage.scoped import MessageRef, UserRef
from app.services.review import DEFAULT_REVIEW_TTL
from app.vk.domain import commands
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor, update_sanction_audit
from app.vk.domain.membership import Directory
from app.vk.domain.moderation import Moderator
from app.vk.domain.portal import PortalStore
from app.vk.domain.reports import Reports
from app.vk.domain.review import Reviews
from app.vk.domain.router import Router
from app.vk.transport.events import CHAT_BASE, ButtonPress, ClientCapabilities, Quote

from .test_moderation import HELP, Analyzer
from .test_runner import PEER, ingest, install_router, message, runtime, send_one

INLINE = ClientCapabilities(True, True, ("callback",))
SUBJECT = UserRef("vk", 15)
MODERATOR = 17
NOTICE_CMID = 20
REVIEW_LABELS = {
    "keep": "Оставить",
    "warn": "Предупредить без удаления",
    "whitelist": "В белый список",
    "delete": "Удалить",
    "kick": "Исключить",
    "mute": "Локальный мут",
    "ban": "Исключить и записать локальный бан",
}
ALL_EFFECTS = EffectCapabilities(
    delete_for_all=True, kick=True, full_message_stream=True, verified_join_stream=True,
)


def inline_options(keyboard):
    wire = json.loads(keyboard)
    assert wire["inline"] is True
    assert all(1 <= len(row) <= 2 for row in wire["buttons"])
    actions = [button["action"] for row in wire["buttons"] for button in row]
    assert all(action["type"] == "callback" for action in actions)
    payloads = [action["payload"] for action in actions]
    assert len(set(payloads)) == len(actions)
    assert all(len(payload) < 64 and set(json.loads(payload)) == {"h"} for payload in payloads)
    return {action["label"]: action["payload"] for action in actions}


def press(payload, *, peer=PEER, actor=MODERATOR, cmid=NOTICE_CMID, key="click"):
    return ButtonPress(bot_id=7, native_peer_id=peer, native_author_id=actor,
                       cmid=cmid, event_id=key, payload_json=payload)


async def rows(path, sql, params=()):
    async with aiosqlite.connect(path) as conn:
        return [tuple(row) for row in await conn.execute_fetchall(sql, params)]


async def setup_review(path, workers, *, capabilities=ALL_EFFECTS, cmid=5,
                       action="review", author=SUBJECT):
    source = await workers.store.allocate_chat(PEER, "conversation")
    async with aiosqlite.connect(path) as conn:
        await conn.execute("INSERT INTO portal_orgs VALUES (1, 17, 'org', 100, 'vk')")
        await conn.execute("UPDATE chats SET org_id = 1 WHERE chat_id = ?", (source.chat_id,))
        await conn.commit()
    await workers.store.update_chat(source, mute_duration=120, ban_duration=180)
    original = message(capabilities=INLINE, cmid=cmid, native_author_id=author.user_id)
    incident = await workers.store.add_event(
        source, user=author, message=MessageRef(source, cmid) if cmid is not None else None,
        verdict="review", action=action, rule_id="fixture", now=int(workers.clock()),
    )
    workers.operations = SQLiteOperations(
        path, clock=workers.clock, on_terminal=update_sanction_audit,
    )
    directory = Directory(workers.client, workers.store, clock=workers.clock)
    executor = SanctionExecutor(
        workers.client, workers.store, workers.operations, directory=directory,
        clock=workers.clock, capabilities=lambda chat: (
            capabilities if chat == source else EffectCapabilities()
        ),
    )
    records = ReviewRecords(path, clock=workers.clock)
    reviews = Reviews(workers.store, directory, records, executor=executor,
                      peers=workers.policy.peers)
    workers.handler = Router(
        workers.store, directory, Moderator(workers.store, clock=workers.clock),
        PortalStore(path, bot_id=7, clock=workers.clock), reviews.buttons, reviews=reviews,
        reports=Reports(path, directory, clock=workers.clock),
    )
    return source, incident, original, reviews, executor


def bind_notice(notice):
    assert notice.peer_id == PEER and notice.menu.bind(NOTICE_CMID)
    return inline_options(notice.menu.keyboard)


def mock_provider(workers, *, target_admin=False, mutation_response=1):
    original = workers.client.call
    writes = []

    async def call(method, params):
        if method == "messages.getConversationMembers":
            assert params["peer_id"] == PEER
            return {"count": 3, "items": [
                {"member_id": SUBJECT.user_id, "is_admin": target_admin, "is_owner": False,
                 "can_kick": True},
                {"member_id": MODERATOR, "is_admin": True},
                {"member_id": -7, "is_admin": True},
            ]}
        if method == "messages.getByConversationMessageId":
            assert params == {"peer_id": PEER, "conversation_message_ids": [5]}
            return {"count": 1, "items": [{"peer_id": PEER, "conversation_message_id": 5,
                                           "from_id": SUBJECT.user_id}]}
        if method in {"messages.delete", "messages.removeChatUser"}:
            writes.append((method, params))
            return mutation_response
        return await original(method, params)

    workers.client.call = call
    return writes


@pytest.mark.parametrize("decision", [
    pytest.param("keep", id="K01-B01"), pytest.param("delete", id="K02-B02"),
    pytest.param("warn", id="K03-B03"), pytest.param("mute", id="K04-B04"),
    pytest.param("kick", id="K05-B05"), pytest.param("ban", id="K06-B06"),
    pytest.param("whitelist", id="K07-B07"),
])
async def test_inline_review_golden_decision(tmp_path, decision):
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, executor = await setup_review(path, workers)
        other = await workers.store.allocate_chat(PEER + 1, "conversation")
        async with aiosqlite.connect(path) as conn:
            await conn.execute("UPDATE chats SET org_id = 1 WHERE chat_id = ?", (other.chat_id,))
            await conn.commit()
        options = bind_notice(await reviews.notice(original, source, incident))
        assert tuple(options) == tuple(REVIEW_LABELS.values())
        click = press(options[REVIEW_LABELS[decision]])
        native = decision in {"delete", "kick", "ban"}
        response = [{"conversation_message_id": 5, "response": 1}] if decision == "delete" else 1
        writes = mock_provider(workers, mutation_response=response)
        claim = await ingest(workers, click)
        await workers.handle(claim)
        assert not await workers.inbox.owns_claim(claim)
        assert workers.client.calls == [("messages.sendMessageEventAnswer", {
            "peer_id": PEER, "user_id": MODERATOR, "event_id": click.event_id,
        })]
        assert not writes
        await workers.handle(await ingest(workers, replace(click, event_id="replay"), "replay"))
        stored = await workers.store.get_event(source, incident)
        assert stored.action == f"manual:{decision}" + ("_pending" if native else "")
        assert await workers.store.count_warnings(source, SUBJECT, now=100) == (decision == "warn")
        assert await workers.store.is_whitelisted(source, SUBJECT) is (decision == "whitelist")
        assert not await workers.store.is_whitelisted(other, SUBJECT)
        _, confirmation = await send_one(workers, 901)
        assert confirmation["peer_id"] == PEER
        if native:
            assert "ещё не подтверждён" in confirmation["message"]
            assert not await workers.store.active_punishments(source, SUBJECT, now=100)
            method = "messages.delete" if decision == "delete" else "messages.removeChatUser"
            operation = await workers.operations.claim(7, ttl_seconds=5, method=method)
            assert operation is not None
            assert operation.operation.peer_id == PEER
            await executor.dispatch_claim(operation)
            expected_params = ({"peer_id": PEER, "cmids": [5], "delete_for_all": 1}
                               if decision == "delete" else
                               {"chat_id": PEER - CHAT_BASE, "member_id": SUBJECT.user_id})
            assert writes == [(method, expected_params)]
            assert (await workers.store.get_event(source, incident)).action == f"manual:{decision}"
        elif decision == "mute":
            assert "права VK не изменены" in confirmation["message"]
        sanctions = await rows(path, 'SELECT platform, chat_id, org_id, kind, effect, "until" '
                               "FROM punishments WHERE kind IN ('mute', 'ban')")
        assert sanctions == (
            [("vk", source.chat_id, 1, decision, "emulated", 220 if decision == "mute" else 280)]
            if decision in {"mute", "ban"} else []
        )
        assert await workers.operations.claim(7, ttl_seconds=5) is None


@pytest.mark.parametrize("capabilities,cmid,expected", [
    pytest.param(EffectCapabilities(), 5, (), id="B02-B04-B05-B06-no-grants"),
    pytest.param(EffectCapabilities(delete_for_all=True, kick=True), 5, ("delete", "kick"),
                 id="B04-B06-no-full-stream"),
    pytest.param(replace(ALL_EFFECTS, verified_join_stream=False), 5, ("delete", "kick", "mute"),
                 id="B06-no-verified-joins"),
    pytest.param(ALL_EFFECTS, None, ("kick", "mute", "ban"), id="B02-no-original-cmid"),
])
async def test_review_only_advertises_available_effects(tmp_path, capabilities, cmid, expected):
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, _ = await setup_review(
            path, workers, capabilities=capabilities, cmid=cmid,
        )
        options = bind_notice(await reviews.notice(original, source, incident))
        assert tuple(options) == tuple(
            REVIEW_LABELS[verb] for verb in ("keep", "warn", "whitelist", *expected)
        )


async def test_no_punish_incident_has_no_review_menu(tmp_path):
    """B01–B07 / K01–K07: the protected incident itself cannot be opened as a review."""
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, _ = await setup_review(
            path, workers, action="review_no_punish",
        )
        assert await reviews.notice(original, source, incident) is None
        assert (await workers.store.get_event(source, incident)).action == "review_no_punish"
        assert await workers.operations.claim(7, ttl_seconds=5) is None


@pytest.mark.parametrize("denial", ["cmid", "self", "target_admin", "immune", "expired"])
async def test_warn_callback_ack_is_not_authorization(tmp_path, denial):
    """K03/B03: deny a bound warn handle without adding a warning or result reply."""
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, _ = await setup_review(path, workers)
        options = bind_notice(await reviews.notice(original, source, incident))
        click = press(options[REVIEW_LABELS["warn"]])
        if denial == "cmid":
            click = replace(click, cmid=NOTICE_CMID + 1)
        if denial == "self":
            click = replace(click, native_author_id=SUBJECT.user_id)
        if denial == "immune":
            await workers.store.grant_immunity(source, SUBJECT, until=140, now=100)
        if denial == "expired":
            workers.clock.now += DEFAULT_REVIEW_TTL
        writes = mock_provider(workers, target_admin=denial == "target_admin")
        await workers.handle(await ingest(workers, click))
        assert workers.client.calls == [("messages.sendMessageEventAnswer", {
            "peer_id": PEER, "user_id": click.native_author_id, "event_id": click.event_id,
        })]
        assert not writes and await workers.operations.claim(7, ttl_seconds=5) is None
        assert (await workers.store.get_event(source, incident)).action == "review"
        assert not await workers.store.count_warnings(source, SUBJECT, now=int(workers.clock()))


@pytest.mark.parametrize("decision,method,response", [
    pytest.param("delete", "messages.delete", [{"conversation_message_id": 6, "response": 1}],
                 id="K02-mismatched-delete-result"),
    pytest.param("kick", "messages.removeChatUser", True, id="K05-ambiguous-kick-result"),
    pytest.param("ban", "messages.removeChatUser", True, id="K06-no-ban-without-confirmed-kick"),
])
async def test_unconfirmed_review_effect_is_not_reported_as_success(
    tmp_path, decision, method, response,
):
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, executor = await setup_review(path, workers)
        options = bind_notice(await reviews.notice(original, source, incident))
        writes = mock_provider(workers, mutation_response=response)
        await workers.handle(await ingest(workers, press(options[REVIEW_LABELS[decision]])))
        operation = await workers.operations.claim(7, ttl_seconds=5, method=method)
        assert operation is not None
        await executor.dispatch_claim(operation)
        assert [called_method for called_method, _ in writes] == [method]
        assert (await workers.operations.get(7, operation.operation.operation_key)).status is (
            OperationStatus.UNKNOWN
        )
        event = await workers.store.get_event(source, incident)
        assert event.action == f"manual:{decision}_unknown"
        assert not await workers.store.active_punishments(source, SUBJECT, now=100)
        _, confirmation = await send_one(workers, 901)
        assert "ещё не подтверждён" in confirmation["message"]
        assert await workers.operations.claim(7, ttl_seconds=5) is None


async def test_review_write_rechecks_org_after_button_authorization(tmp_path, monkeypatch):
    """K02 exercises the shared K01–K07 fenced write after authorization."""
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, _ = await setup_review(path, workers)
        options = bind_notice(await reviews.notice(original, source, incident))
        writes = mock_provider(workers)
        settle = ReviewRecords.settle

        async def move_before_settle(self, claim, src, dest, **kw):
            async with aiosqlite.connect(path) as conn:
                await conn.execute("INSERT INTO portal_orgs VALUES (2, 18, 'new', 100, 'vk')")
                await conn.execute("UPDATE chats SET org_id = 2 WHERE chat_id = ?", (src.chat_id,))
                await conn.commit()
            return await settle(self, claim, src, dest, **kw)

        monkeypatch.setattr(ReviewRecords, "settle", move_before_settle)
        click = press(options[REVIEW_LABELS["delete"]])
        await workers.handle(await ingest(workers, click))
        assert (await workers.store.get_chat(source)).org_id == 2
        assert await rows(path, "SELECT org_id, action FROM events WHERE id = ?", (incident,)) == [
            (1, "review"),
        ]
        assert not writes and await workers.operations.claim(7, ttl_seconds=5) is None


async def test_review_write_rolls_back_when_result_reply_cannot_be_queued(tmp_path):
    """K02: decision, effect and confirmation commit together; the bound button survives."""
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, _ = await setup_review(path, workers)
        options = bind_notice(await reviews.notice(original, source, incident))
        writes = mock_provider(workers)
        click = press(options[REVIEW_LABELS["delete"]])
        async with aiosqlite.connect(path) as conn:
            await conn.execute("""
                CREATE TRIGGER fail_review_reply BEFORE INSERT ON vk_operations
                WHEN NEW.method = 'messages.send'
                BEGIN SELECT RAISE(ABORT, 'review reply failure'); END
            """)
            await conn.commit()
            claim = await ingest(workers, click)
            with pytest.raises(sqlite3.IntegrityError, match="review reply failure"):
                await workers.handle(claim)
            assert await workers.inbox.owns_claim(claim)
            assert (await workers.store.get_event(source, incident)).action == "review"
            assert not await rows(path, "SELECT method FROM vk_operations")
            assert not writes
            await conn.execute("DROP TRIGGER fail_review_reply")
            await conn.commit()
        await workers.handle(claim)
        assert not await workers.inbox.owns_claim(claim)
        assert (await workers.store.get_event(source, incident)).action == "manual:delete_pending"
        assert await rows(path, "SELECT method, status FROM vk_operations ORDER BY method") == [
            ("messages.delete", "queued"), ("messages.send", "queued"),
        ]


async def test_portal_full_picker_issues_only_selected_org_code(tmp_path, monkeypatch):
    """B08/B09, K09 (zero and many), B10/K10 (option 10, stale and cross-peer taps)."""
    peer = SUBJECT.user_id
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        code_click = None
        for start_cmid, org_count in ((2, 0), (6, 10)):
            workers.clock.now += 3
            await workers.handle(await ingest(workers, message(
                native_peer_id=peer, cmid=start_cmid, text="/start", capabilities=INLINE,
            ), f"start-{org_count}"))
            _, prompt = await send_one(workers, [{
                "peer_id": peer, "message_id": 991, "conversation_message_id": start_cmid + 1,
            }])
            assert prompt["peer_ids"] == [peer]
            options = inline_options(prompt["keyboard"])
            assert tuple(options) == (
                "Создать организацию", "Получить код подключения", "Привязать к аккаунту сайта",
            )
            code_click = press(options["Получить код подключения"], peer=peer, actor=peer,
                               cmid=start_cmid + 1, key=f"code-{org_count}")
            await workers.handle(await ingest(workers, code_click, f"code-{org_count}"))
            if org_count == 0:
                _, empty = await send_one(workers, 992)
                assert empty["peer_id"] == peer and "Сначала создайте" in empty["message"]
                async with aiosqlite.connect(path) as conn:
                    await conn.executemany("INSERT INTO portal_orgs VALUES (?, ?, ?, ?, ?)", [
                        (i, peer, "Одинаковое имя\n" * 8, 100, "vk") for i in range(1, 11)
                    ] + [(11, peer, "TG", 99, "telegram"), (12, 99, "Other VK", 99, "vk")])
                    await conn.commit()

        _, picker = await send_one(workers, [{
            "peer_id": peer, "message_id": 993, "conversation_message_id": 8,
        }])
        assert picker["peer_ids"] == [peer] and "Для какой организации" in picker["message"]
        assert "keyboard" not in picker  # message_event did not attest keyboard capabilities
        labels = picker["message"].splitlines()[-10:]
        assert len(set(labels)) == 10
        for n, label in enumerate(labels, 1):
            assert label.startswith(f"{n}. ") and label.endswith(f" · {n}")
            assert label.isprintable() and len(label.partition(". ")[2]) <= 40
        selected = message(native_peer_id=peer, cmid=9, text="10", reply=Quote(-7, "", peer, 8))
        for n, event in enumerate((
            replace(code_click, event_id="stale"), replace(selected, reply=None),
            replace(selected, native_peer_id=PEER, reply=Quote(-7, "", PEER, 8)),
            replace(selected, native_author_id=99),
        )):
            await workers.handle(await ingest(workers, event, f"invalid-{n}"))
        assert not await rows(path, "SELECT org_id FROM portal_codes")
        assert await workers.operations.claim(7, ttl_seconds=5) is None

        claim = await ingest(workers, selected, "select-ten")
        provider = workers.client.call

        async def check_committed_send(method, params):
            if method == "messages.send":
                assert not await workers.inbox.owns_claim(claim)
                assert await rows(path, "SELECT org_id FROM portal_codes") == [(10,)]
            return await provider(method, params)

        workers.client.call = check_committed_send
        before = len(workers.client.calls)
        workers.client.answer = 994
        await workers.handle(claim)
        assert [method for method, _ in workers.client.calls[before:]] == [
            "messages.isMessagesFromGroupAllowed", "messages.send",
        ]
        method, payload = workers.client.calls[-1]
        stamp = int(workers.clock())
        (code, org, platform, kind, role, address, expiry), = await rows(path, """
            SELECT code, org_id, platform, kind, role_key, telegram_id, expires_at FROM portal_codes
        """)
        assert (org, platform, kind, role, address, expiry) == (
            10, "vk", "connect", "owner", peer, stamp + 300,
        )
        assert method == "messages.send" and payload["peer_id"] == peer
        assert code in payload["message"]
        await workers.handle(await ingest(workers, replace(selected, cmid=10), "replay-select-ten"))
        assert len(workers.client.calls) == before + 2
        assert await rows(path, "SELECT org_id FROM portal_codes") == [(10,)]
        assert all(code not in (params or "") for (params,) in await rows(
            path, "SELECT params_json FROM vk_operations",
        ))


async def test_portal_create_button_cannot_move_to_another_private_or_group_peer(
    tmp_path, monkeypatch,
):
    """K08/B08: only the bound private menu creates an org and its VK owner membership."""
    peer = SUBJECT.user_id
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        await workers.store.allocate_chat(PEER, "conversation")
        await workers.store.allocate_chat(MODERATOR, "dm")
        await workers.handle(await ingest(workers, message(
            native_peer_id=peer, text="/start", capabilities=INLINE,
        ), "start-create"))
        _, prompt = await send_one(workers, [{
            "peer_id": peer, "message_id": 900, "conversation_message_id": NOTICE_CMID,
        }])
        options = inline_options(prompt["keyboard"])
        click = press(options["Создать организацию"], peer=peer, actor=peer)
        for event in (replace(click, native_peer_id=PEER, event_id="group"), replace(
            click, native_peer_id=MODERATOR, native_author_id=MODERATOR, event_id="other-owner",
        )):
            await workers.handle(await ingest(workers, event, event.event_id))
        assert not await rows(path, "SELECT id FROM portal_orgs")
        await workers.handle(await ingest(workers, click))
        await workers.handle(await ingest(workers, replace(click, event_id="replay"), "replay"))
        (org,), = await rows(path, "SELECT id FROM portal_orgs")
        assert await rows(path, "SELECT owner_platform, owner_telegram_id FROM portal_orgs") == [
            ("vk", peer),
        ]
        members = await rows(
            path, "SELECT org_id, platform, telegram_id, role_key FROM portal_members",
        )
        assert members == [(org, "vk", peer, "owner")]
        _, result = await send_one(workers, 901)
        assert result["peer_id"] == peer and "Организация создана" in result["message"]
        assert await workers.operations.claim(7, ttl_seconds=5) is None


@pytest.mark.parametrize("capabilities,terminal,warnings_after", [
    pytest.param(EffectCapabilities(), None, 2, id="K03-unavailable"),
    pytest.param(ALL_EFFECTS, OperationStatus.SUCCEEDED, 0, id="K03-confirmed"),
    pytest.param(ALL_EFFECTS, OperationStatus.UNKNOWN, 2, id="K03-unconfirmed"),
])
async def test_review_warn_treats_limit_effect_separately(
    tmp_path, capabilities, terminal, warnings_after,
):
    async with runtime(tmp_path) as (path, workers):
        source, incident, original, reviews, executor = await setup_review(
            path, workers, capabilities=capabilities,
        )
        await workers.store.update_chat(source, max_warnings=2, limit_action="kick")
        await workers.store.add_warning(source, SUBJECT, now=99)
        options = bind_notice(await reviews.notice(original, source, incident))
        writes = mock_provider(workers, mutation_response=(
            1 if terminal is OperationStatus.SUCCEEDED else True
        ))
        await workers.handle(await ingest(workers, press(options[REVIEW_LABELS["warn"]])))
        assert (await workers.store.get_event(source, incident)).action == "manual:warn"
        assert await workers.store.count_warnings(source, SUBJECT, now=100) == 2
        assert not writes
        _, reply = await send_one(workers, 901)
        assert "Предупреждение записано. Сообщение не удалено." in reply["message"]
        if terminal is None:
            assert "Мера на лимите недоступна" in reply["message"]
            assert "только варн" in reply["message"]
        else:
            assert "Мера на лимите поставлена в очередь" in reply["message"]
            assert "результат ещё не подтверждён" in reply["message"]
            operation = await workers.operations.claim(7, ttl_seconds=5,
                                                        method="messages.removeChatUser")
            assert operation is not None
            await executor.dispatch_claim(operation)
            assert (await workers.operations.get(7, operation.operation.operation_key)).status is (
                terminal
            )
            assert writes == [("messages.removeChatUser", {
                "chat_id": PEER - CHAT_BASE, "member_id": SUBJECT.user_id,
            })]
        assert await workers.store.count_warnings(source, SUBJECT, now=100) == warnings_after
        assert (await workers.store.get_event(source, incident)).action == "manual:warn"
        assert await workers.operations.claim(7, ttl_seconds=5) is None


async def test_report_cannot_make_no_punish_original_deletable(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        source, protected, _, _, _ = await setup_review(
            path, workers, action="review_no_punish",
        )
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        mock_provider(workers)
        report = message(native_author_id=MODERATOR, cmid=6, text="/report",
                         reply=Quote(SUBJECT.user_id, "", PEER, 5), capabilities=INLINE)
        await workers.handle(await ingest(workers, report, "report-protected"))
        assert (await workers.store.get_event(source, protected)).action == "review_no_punish"
        assert await rows(path, "SELECT id FROM reports") == []
        _, sent = await send_one(workers, 900)
        assert "повторную проверку" in sent["message"] and "keyboard" not in sent
        assert await workers.operations.claim(7, ttl_seconds=5, method="messages.delete") is None


async def test_help_notice_cooldown_is_independent_of_delivery_dedup(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        source, _, _, _, executor = await setup_review(path, workers, action="review_no_punish")
        await workers.store.update_chat(source, mode="auto")
        assert not mock_provider(workers)
        directory = Directory(workers.client, workers.store, clock=workers.clock)
        records = ModerationRecords(path, clock=workers.clock)
        reviews = Reviews(workers.store, directory, ReviewRecords(path, clock=workers.clock),
                          peers=workers.policy.peers, executor=executor, clock=workers.clock)
        workers.handler = Router(
            workers.store, directory, Moderator(
                workers.store, Analyzer(HELP), directory=directory, executor=executor,
                records=records, clock=workers.clock,
            ), PortalStore(path, bot_id=7, clock=workers.clock), reviews.buttons,
            records=records, reviews=reviews,
        )
        for seconds, cmid in ((100, 11), (129, 12), (130, 13)):
            workers.clock.now = seconds
            event = message(cmid=cmid, text="fixture topic", native_author_id=SUBJECT.user_id)
            await workers.handle(await ingest(workers, event, f"help-{cmid}"))
        assert await rows(path, "SELECT message_id, action FROM events ORDER BY id") == [
            (5, "review_no_punish"), (11, "review_no_punish"), (12, "review_no_punish"),
            (13, "review_no_punish"),
        ]
        assert await rows(path, "SELECT method, status FROM vk_operations") == [
            ("messages.send", "queued"), ("messages.send", "queued"),
        ]
        assert not await rows(path, "SELECT id FROM warnings")
        _, wire = await send_one(workers, [{"peer_id": PEER, "conversation_message_id": 90}])
        assert "психологической поддержки" in wire["message"]
        assert "fixture topic" not in wire["message"] and "keyboard" not in wire
