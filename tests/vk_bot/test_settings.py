from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.commands import Access
from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore, UserRef
from app.vk.domain import commands
from app.vk.domain.commands import dispatch_command
from app.vk.domain.settings import parse_setting
from app.vk.transport.events import IncomingMessage, Quote

PEER = 2_000_000_200
ACTOR = 123
TARGET = UserRef("vk", 456)


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    path = tmp_path / "common.db"
    conn = await connect(path)
    try:
        await init_db(conn)
        a = await ScopedStore.open(path, bot_id=101)
        try:
            b = await ScopedStore.open(path, bot_id=202)
            try:
                now = iter(range(10_000))
                monkeypatch.setattr(commands, "monotonic", lambda: float(next(now)))
                monkeypatch.setattr(commands, "time", lambda: 100.0)
                yield a, await a.allocate_chat(PEER, "conversation"), b, await b.allocate_chat(
                    PEER, "conversation",
                )
            finally:
                await b.close()
        finally:
            await a.close()
    finally:
        await conn.close()


async def run(store, chat, text, *, access=Access.ADMIN, reply=None, **kwargs):
    event = IncomingMessage(
        bot_id=store.bot_id, native_peer_id=chat.native_peer_id, native_author_id=ACTOR,
        text=text, reply=reply,
    )
    result = await dispatch_command(event, chat, store, access=access, **kwargs)
    return "\n".join(result)


@pytest.mark.parametrize("sentinel", ["0", "off", "нет", "бессрочно", "навсегда"])
@pytest.mark.parametrize(("name", "field"), [
    ("muteduration", "mute_duration"), ("banduration", "ban_duration"),
])
def test_duration_sentinels(name, field, sentinel):
    assert dict(parse_setting(name, sentinel).fields) == {field: 0}


@pytest.mark.parametrize("alias", ["default", "reset", "сброс", "умолчание"])
def test_warn_action_reset(alias):
    assert dict(parse_setting("warnaction", alias).fields) == {
        "limit_action": None, "limit_duration": 0,
    }
    with pytest.raises(ValueError):
        parse_setting("warnaction", alias + " 2h")


@pytest.mark.parametrize(("alias", "stored"), [
    ("игнор", "ignore"), ("не проверять", "ignore"), ("reanalyze", "reanalyze"),
    ("проверять", "reanalyze"), ("delete", "delete"), ("удалять", "delete"),
])
def test_edit_policy_aliases(alias, stored):
    assert dict(parse_setting("editpolicy", alias).fields) == {"edit_policy": stored}


async def test_settings_validate_and_write_only_to_resolved_scope(setup):
    a, chat, b, foreign = setup
    original = await b.get_chat(foreign)
    commands_to_state = (
        ("!ВКЛ", "mode", "review"), ("/mode auto", "mode", "auto"),
        ("/off", "mode", "off"), ("/threshold 0 100", "block_threshold", 100),
        ("/threshold", "review_threshold", 0), ("/muteduration 2 часа", "mute_duration", 7200),
        ("/banduration 1 день", "ban_duration", 86400), ("/warnlimit 20", "max_warnings", 20),
        ("/warnaction mute 3h", "limit_duration", 10800),
        ("/warnaction ban", "limit_action", "ban"), ("/warnaction kick", "limit_action", "kick"),
        ("/warnaction reset", "limit_action", None),
        ("/editpolicy не проверять", "edit_policy", "ignore"),
    )
    for text, key, value in commands_to_state:
        assert "Использование" not in await run(a, chat, text)
        assert getattr(await a.get_chat(chat), key) == value

    snapshot = await a.get_chat(chat)
    for text in ("/threshold 8 8", "/threshold -1 100", "/threshold 1 101", "/warnlimit 0",
                 "/warnlimit 21", "/warnlimit ٢", "/warnaction kick 1d", "/banduration 1h 2часа"):
        assert await run(a, chat, text)
    assert "нет прав" in await run(a, chat, "/mode auto", access=Access.AUDITOR)
    assert await a.get_chat(chat) == snapshot
    assert await b.get_chat(foreign) == original
    settings = await run(a, chat, "/settings", access=Access.AUDITOR)
    assert "локальные меры" in settings and "правок в VK не подтверждена" in settings


async def test_stopword_reuses_options_and_reports_duplicate_and_missing(setup):
    a, chat, b, foreign = setup
    await a.set_filter(chat, "stopwords", enabled=False, weight=0.5, threshold=70,
                       options={"custom": True})
    assert "добавлено" in await run(a, chat, ".СТОПСЛОВО добавить ЖЁЛТЫЙ", access=Access.MODERATOR)
    assert "уже" in await run(a, chat, "/stopword add жёлтый")
    assert "Введите целую оценку" in await run(a, chat, "/stopword weight 101")
    assert "55" in await run(a, chat, "/stopword вес 55")
    assert "жёлтый" in await run(a, chat, "/stopword список")
    row, = await a.list_filters(chat)
    assert (row.enabled, row.weight, row.threshold, row.options) == (
        False, 0.5, 70, {"custom": True, "words": ["жёлтый"], "score": 55},
    )
    assert await b.list_filters(foreign) == []
    assert "удалено" in await run(a, chat, "/stopword убрать ЖЁЛТЫЙ")
    assert "нет в списке" in await run(a, chat, "/stopword remove ЖЁЛТЫЙ")


async def test_scoped_reads_hide_private_content_and_internal_codes(setup):
    a, chat, b, foreign = setup
    await a.touch_user(chat, TARGET, username="someone", full_name="Name [id1|spoof]", joined=True)
    await b.touch_user(foreign, TARGET, username="someone", full_name="Other Name")
    own = await a.add_event(chat, verdict="review", user=TARGET, rule_id="local_private_code",
                            action="review", findings=[{"text": "PRIVATE_FINDING"}], now=100)
    await a.add_event(chat, verdict="review", user=TARGET, action="manual:keep", now=100)
    other = await b.add_event(foreign, verdict="review", user=TARGET, action="review", now=100)
    await a.add_warning(chat, TARGET, reason="PRIVATE_REASON")
    await a.add_punishment(chat, TARGET, kind="mute", source="manual", effect="emulated")

    for text in ("/lastlog", "/stats", "/queue 999", f"/case #{own}", "/status @someone"):
        result = await run(a, chat, text, access=Access.AUDITOR)
        assert "PRIVATE" not in result and "local_private_code" not in result
        if not text.startswith("/case"):
            assert f"№ {other} ·" not in result
        assert "Other Name" not in result
    assert "1/1" in await run(a, chat, "/queue 999")
    assert f"№ {own} ·" in await run(a, chat, "/queue")
    assert "не найден" in await run(a, chat, f"/case {other}")
    assert "запрет писать (бессрочно)" in await run(a, chat, "/status 456")
    assert "Вы в этом чате" in await run(a, chat, "/me", access=Access.ALL)
    secret = AsyncMock(return_value=("SECRET_PRIVATE_CASE",))
    assert "SECRET" not in await run(a, chat, f"/case #{own}", command_effect=secret)
    secret.assert_awaited_once()


async def test_scoped_whitelist_and_staff(setup):
    a, chat, b, foreign = setup
    quote = Quote(-333, "", PEER, 17)
    assert "добавлен" in await run(a, chat, "/wl add 500", reply=quote)
    assert "уже" in await run(a, chat, "/wl add -333")
    assert "-333" in await run(a, chat, "/wl list")
    assert "пока никого нет" in await run(b, foreign, "/wl")
    assert "удалён" in await run(a, chat, "/wl remove -333")
    assert "однозначно" in await run(a, chat, "/wl add @someone")
    assert "не удалось" in (await run(a, chat, "/staffadd mod 456")).lower()
    await a.touch_user(chat, TARGET, username="someone")
    assert "456" in await run(a, chat, "/staffadd moderator 456")
    assert await a.get_staff_role(chat, TARGET) == "moderator"
    assert await b.get_staff_role(foreign, TARGET) is None
    assert "Права VK не изменены" in await run(a, chat, "/staffdel 456")
    assert await a.get_staff_role(chat, TARGET) is None


async def test_queue_pages_and_lastlog_limit(setup):
    store, chat, _, _ = setup
    ids = [await store.add_event(chat, verdict="review", action="review", now=1) for _ in range(22)]
    first = (await run(store, chat, "/queue")).splitlines()
    last = (await run(store, chat, "/queue 999")).splitlines()
    assert "стр. 1/3" in first[0] and sum(line.startswith("№ ") for line in first) == 10
    assert first[2].startswith(f"№ {ids[-1]} ·")
    assert "стр. 3/3" in last[0] and sum(line.startswith("№ ") for line in last) == 2
    assert any(line.startswith(f"№ {ids[0]} ·") for line in last)
    assert (await run(store, chat, "/lastlog")).count("№ ") == 5
    assert (await run(store, chat, "/lastlog 999")).count("№ ") == 20


async def test_scoped_log_clear_and_unwired_destination(setup):
    store, chat, _, _ = setup
    effect = AsyncMock(return_value=None)
    destination = PEER + 1
    assert await run(store, chat, f"/setlog {destination}", command_effect=effect) == (
        commands.UNAVAILABLE
    )
    assert effect.await_args.args[0].args == destination
    assert await store.resolve_log_chat(chat) is None
    assert "отключена" in await run(store, chat, "/dellog", access=Access.MODERATOR)
