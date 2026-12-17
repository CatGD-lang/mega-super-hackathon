import asyncio
import json
from dataclasses import replace

import pytest

from app.db.vk_storage.scoped import ChatRef
from app.vk.domain.buttons import MENU_TTL, ButtonRegistry, Choice, ReviewTarget
from app.vk.transport.events import (
    CHAT_BASE,
    ButtonPress,
    ClientCapabilities,
    IncomingMessage,
    Quote,
)

CALLBACK = ClientCapabilities(True, True, ("callback", "text"))
TEXT = ClientCapabilities(True, False, ("text",))
OPTIONS = (Choice("Создать", "create"), Choice("Код", "code"))


def dm(*, capabilities=CALLBACK):
    return IncomingMessage(
        bot_id=10, native_peer_id=42, native_author_id=42, cmid=1, capabilities=capabilities,
    )


def payload(menu, index=0):
    keyboard = json.loads(menu.keyboard_json)
    return keyboard["buttons"][index // 2][index % 2]["action"]["payload"]


@pytest.mark.asyncio
async def test_callback_requires_binding_scope_and_strict_opaque_payload():
    issuer = ButtonRegistry(bot_id=10)
    menu = issuer.prepare(dm(), OPTIONS)
    data = payload(menu)
    token = json.loads(data)["h"]
    assert menu.mode == "callback"
    assert set(json.loads(data)) == {"h"}
    assert len(data) < 64 and token not in repr(menu)
    press = ButtonPress(bot_id=10, native_peer_id=42, native_author_id=42, cmid=2,
                        payload_json=data, event_id="private-ack-id")
    assert await issuer.resolve(press) is None
    assert not menu.bind(1)
    assert menu.bind(2) and not menu.bind(3)
    for fields in (
        {"bot_id": 11}, {"native_peer_id": CHAT_BASE + 1}, {"native_author_id": 43},
        {"cmid": None}, {"cmid": 3}, {"payload_json": '{"h":"' + 'x' * 22 + '"}'},
        {"payload_json": f'{{"h":"{token}","action":"create"}}'},
        {"payload_json": f'{{"h":"{token}","h":"{token}"}}'},
        {"payload_json": f'[["h","{token}"]]'}, {"payload_json": '{"cmd":"portal:create"}'},
    ):
        assert await issuer.resolve(replace(press, **fields)) is None
    assert await ButtonRegistry(bot_id=10).resolve(press) is None
    selection = await issuer.resolve(press)
    assert selection.choice == OPTIONS[0] and selection.menu_cmid == 2
    assert token not in repr(selection) and press.event_id not in repr(selection)
    assert selection.take_portal(replace(press)) is None
    assert selection.take_portal(press) == OPTIONS[0]
    assert selection.take_portal(press) is None
    assert await issuer.resolve(replace(press, event_id="another-ack")) is None


@pytest.mark.asyncio
async def test_text_fallback_is_not_a_command_and_rejects_stale_options():
    issuer = ButtonRegistry(bot_id=10)
    event = dm(capabilities=TEXT)
    old = issuer.prepare(dm(), OPTIONS, allow_callback=False)
    assert old.mode == "text" and old.bind(2)
    menu = issuer.prepare(event, OPTIONS)
    assert menu.bind(4)
    answer = replace(event, cmid=5, text="Код", payload_json=payload(menu, 1))
    for fields in (
        {"payload_json": None}, {"payload_json": payload(old, 1)}, {"text": "Создать"},
        {"cmid": 4}, {"reply": Quote(-10, "", 42, 2)},
    ):
        assert await issuer.resolve(replace(answer, **fields)) is None
    assert (await issuer.resolve(answer)).choice == OPTIONS[1]
    assert await issuer.resolve(answer) is None


@pytest.mark.asyncio
async def test_number_only_for_explicit_same_peer_bot_reply_and_before_ttl():
    now = [0]
    issuer = ButtonRegistry(bot_id=10, clock=lambda: now[0])
    event = dm(capabilities=ClientCapabilities())
    menu = issuer.prepare(event, OPTIONS)
    assert "2. Код" in menu.text_suffix and menu.keyboard_json is None and menu.bind(2)
    quote = Quote(-10, "", 42, 2)
    answer = replace(event, cmid=3, text="2", reply=quote)
    for fields in (
        {"reply": None}, {"reply": replace(quote, native_peer_id=43)},
        {"reply": replace(quote, native_author_id=42)}, {"reply": replace(quote, cmid=1)},
        {"text": "２"}, {"text": "02"}, {"text": "3"}, {"text": "/2"},
        {"reply": None, "forwards": (quote,)}, {"payload_json": "{}"},
    ):
        assert await issuer.resolve(replace(answer, **fields)) is None
    now[0] = MENU_TTL
    assert await issuer.resolve(answer) is None
    assert issuer.prepare(event, OPTIONS).bind(4)
    answer = replace(answer, cmid=5, reply=replace(quote, cmid=4))
    assert (await issuer.resolve(answer)).choice == OPTIONS[1]
    assert await issuer.resolve(answer) is None


@pytest.mark.asyncio
async def test_review_checks_source_authority_once_and_consumes_sibling_presentations():
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []
    source = ChatRef("vk", -(2**52), 10, CHAT_BASE + 1, "conversation")
    target = ReviewTarget(source, 50, 67)
    authorized = False

    async def authorize(event, selection):
        calls.append((event.native_author_id, selection.review, selection.menu_cmid))
        if not authorized:
            return False
        started.set()
        await finish.wait()
        return True

    issuer = ButtonRegistry(bot_id=10, authorize_review=authorize)
    event = replace(dm(), native_peer_id=CHAT_BASE + 2)
    actions = (Choice("Оставить", "keep"), Choice("Удалить", "delete"))
    primary = issuer.prepare(event, actions, review=target)
    sibling = issuer.prepare(event, actions, review=target, actor_id=43)
    assert primary.bind(2) and sibling.bind(3)
    press = ButtonPress(bot_id=10, native_peer_id=event.native_peer_id, native_author_id=42,
                        cmid=2, payload_json=payload(primary), event_id="a")
    other = replace(press, native_author_id=43, cmid=3, payload_json=payload(sibling))
    assert await issuer.resolve(replace(press, native_peer_id=source.native_peer_id)) is None
    assert await issuer.resolve(replace(press, native_author_id=43)) is None
    assert not calls
    assert await issuer.resolve(press) is None  # log visibility isn't authorization
    authorized = True
    winning = asyncio.create_task(issuer.resolve(press))
    await started.wait()
    assert await issuer.resolve(other) is None
    finish.set()
    selection = await winning
    assert selection.review == target and selection.choice.action == "keep"
    assert selection.take_portal(press) is None
    assert calls == [(42, target, 2), (42, target, 2)]
    assert await issuer.resolve(other) is None
    with pytest.raises(ValueError, match="already selected"):
        issuer.prepare(event, actions, review=target)


def test_review_fails_closed_without_authorizer_and_portal_cannot_be_in_group():
    issuer = ButtonRegistry(bot_id=10)
    event = replace(dm(), native_peer_id=CHAT_BASE + 2)
    target = ReviewTarget(ChatRef("vk", -(2**52), 10, CHAT_BASE + 1, "conversation"), 50, 67)
    with pytest.raises(ValueError, match="review scope"):
        issuer.prepare(event, (Choice("Оставить", "keep"),), review=target)
    with pytest.raises(ValueError, match="private"):
        issuer.prepare(event, OPTIONS)


@pytest.mark.asyncio
async def test_review_rechecks_expiry_after_external_authorization():
    now = [0]
    event = replace(dm(), native_peer_id=CHAT_BASE + 2)
    target = ReviewTarget(ChatRef("vk", -(2**52), 10, CHAT_BASE + 1, "conversation"), 50, 67)

    async def authorize(_event, _selection):
        now[0] = 1
        return True

    issuer = ButtonRegistry(bot_id=10, authorize_review=authorize, clock=lambda: now[0])
    menu = issuer.prepare(event, (Choice("Оставить", "keep"),), review=target, ttl=1)
    assert menu.bind(2)
    assert await issuer.resolve(ButtonPress(
        bot_id=10, native_peer_id=event.native_peer_id, native_author_id=42, cmid=2,
        payload_json=payload(menu), event_id="expired-during-authorization",
    )) is None


async def test_fenced_review_failure_preserves_bound_menu_for_another_click():
    async def authorize(_event, _selection):
        return True

    event = replace(dm(), native_peer_id=CHAT_BASE + 2)
    target = ReviewTarget(ChatRef("vk", -(2**52), 10, CHAT_BASE + 1, "conversation"), 50, 67)
    issuer = ButtonRegistry(bot_id=10, authorize_review=authorize)
    menu = issuer.prepare(event, (Choice("Оставить", "keep"),), review=target)
    assert menu.bind(2)
    press = ButtonPress(bot_id=10, native_peer_id=event.native_peer_id, native_author_id=42,
                        cmid=2, payload_json=payload(menu), event_id="first")
    selection = await issuer.resolve(press)
    assert issuer.take_review(press, selection)
    assert not issuer.take_review(press, selection)
    issuer.finish_review(selection, committed=False)
    again = replace(press, event_id="second")
    selection = await issuer.resolve(again)
    assert issuer.take_review(again, selection)
    issuer.finish_review(selection, committed=True)
    assert await issuer.resolve(replace(again, event_id="third")) is None
