from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from app.analysis.base import ActionHint, Category, Finding, Severity, Verdict, VerdictAction
from app.commands import PREFIXES, Access, implemented_commands
from app.db.vk_storage.scoped import ChatRef, MessageRef, UserRef
from app.vk.domain import commands
from app.vk.domain.commands import (
    ExportArgs,
    MessageArgs,
    NickTarget,
    SanctionArgs,
    TargetArgs,
    dispatch_command,
    match_command,
    parse_arguments,
    render_check,
    render_plain,
)
from app.vk.transport.events import IncomingMessage, Quote

GROUP = ChatRef("vk", -(2**52), 101, 2_000_000_008, "conversation")
DM = ChatRef("vk", -(2**52) - 1, 101, 7, "dm")


def event(text, chat=GROUP, **kwargs):
    return IncomingMessage(
        text=text, bot_id=chat.bot_id, native_peer_id=chat.native_peer_id,
        native_author_id=7, chat_id=chat.chat_id, **kwargs,
    )


class Store:
    bot_id = 101

    async def resolve_chat(self, native_peer_id):
        return {GROUP.native_peer_id: GROUP, DM.native_peer_id: DM}.get(native_peer_id)


@pytest.mark.parametrize("prefix", PREFIXES)
def test_registry_canonical_names_and_aliases(prefix):
    for spec in implemented_commands():
        for word in spec.words:
            match = match_command(f" {prefix}{word.upper()}@SHIELD\n some ARG  ", "shield")
            assert match.spec is spec
            assert match.raw == "some ARG"


@pytest.mark.parametrize("text", ["ping", "x /ping", "/", "/foo", "/ping@", "/ping@other"])
def test_unknown_and_foreign_commands(text):
    assert match_command(text, "shield") is None
    assert match_command("/ping@shield") is None


@pytest.mark.parametrize(("text", "quote", "expected"), [
    ("/rating [id5|Shown Name]", None, TargetArgs(UserRef("vk", 5))),
    ("/rating @name", None, TargetArgs(NickTarget("name"))),
    ("/rating 3", Quote(8, "", GROUP.native_peer_id), TargetArgs(UserRef("vk", 8))),
    ("/rating 3", Quote(8, "", GROUP.native_peer_id + 1), TargetArgs(UserRef("vk", 3))),
    ("/mute [id5|Shown Name] 2д 3h Причина", None,
     SanctionArgs(UserRef("vk", 5), 183600, "Причина")),
    ("/mute 1h 12345", None, SanctionArgs(UserRef("vk", 12345), 3600)),
    ("/mute спам", Quote(8, "", GROUP.native_peer_id),
     SanctionArgs(UserRef("vk", 8), None, "спам")),
    ("/mute 2h @name спам", Quote(8, "", GROUP.native_peer_id),
     SanctionArgs(UserRef("vk", 8), 7200, "@name спам")),
    ("/staffadd [id5|Модератор Иван] aud", None, TargetArgs(UserRef("vk", 5), "auditor")),
    ("/wl add -211", None, TargetArgs(UserRef("vk", -211), "add")),
    ("/report причина  жалобы", Quote(8, "", GROUP.native_peer_id, 23),
     MessageArgs(MessageRef(GROUP, 23), "причина жалобы")),
    ("/unpin", None, MessageArgs()),
    ("/lastlog 000000000000008", None, 8),
    ("/lastlog ٩٩٩٩٩٩٩٩٩٩٩٩", None, 20),
    ("/queue 1234567 ignored", None, 123456),
    ("/case #23 ignored", None, 23),
    ("/export", None, ExportArgs(7 * 86400)),
    ("/export 36h", None, ExportArgs(36 * 3600)),
    ("/kickall", None, 3600),
])
def test_typed_arguments(text, quote, expected):
    assert parse_arguments(match_command(text), event(text, reply=quote), GROUP).args == expected


@pytest.mark.parametrize("text", [
    "/rating extra text", "/rating 0", "/rating 4503599627370496", "/rating ۱۲۳",
    "/rating [id45|label] extra", "/mute 1h 2часа 12345", "/mute 45", "/unmute 1h",
    "/staffdel 12 13", "/staffadd moderator 12 auditor", "/case #4567890123456789012",
    "/export 91", "/export 0", "/setlog @wall", "/setlog 7", "/setlog 2000000008",
    "/setrules <script>no</script>", "/check", "/rollback &lt;1h&gt;",
])
def test_rejects_bad_arguments(text):
    with pytest.raises(ValueError):
        parse_arguments(match_command(text), event(text), GROUP)


def test_guarded_reply_and_rating_usage():
    foreign = Quote(9, "", GROUP.native_peer_id + 1, 23)
    for text in ("/pin", "/unpin", "/report"):
        with pytest.raises(ValueError):
            parse_arguments(match_command(text), event(text, reply=foreign), GROUP)
    local = Quote(9, "", GROUP.native_peer_id, 23)
    with pytest.raises(ValueError):
        text = "/rating invalid"
        parse_arguments(match_command(text), event(text, reply=local), GROUP)


async def test_dispatch_gate_and_throttle(monkeypatch):
    store = Store()
    now = [10.0]
    monkeypatch.setattr(commands, "monotonic", lambda: now[0])
    effect = AsyncMock(return_value=("effect",))

    async def call(text, *, chat=GROUP, access=Access.ALL, **kwargs):
        return await dispatch_command(event(text, chat), chat, store, access=access,
                                      command_effect=effect, **kwargs)

    assert await call("regular text") is None
    assert await call("/mode@wrong off", shortname="shield") is None
    assert "нет прав" in (await call("/mode off"))[0]
    assert await call("/ping") == ()
    assert await call("/ping", chat=DM) == ("🟢 Я на связи.",)
    now[0] += 1
    assert "в группе" in (await call("/mode off", chat=DM, access=Access.ADMIN))[0]
    assert (await call("!/pING")) is None
    assert await call("!ПИНГ") == ("🟢 Я на связи.",)
    effect.assert_not_awaited()


async def test_help_start_hidden_and_effect_contract():
    portal = AsyncMock(return_value=("Панель",))
    assert await dispatch_command(event("/start", DM), DM, Store(), access=Access.ADMIN,
                                  portal_start=portal) == ("Панель",)
    portal.assert_awaited_once_with(event("/start", DM), DM)
    help_dm = "\n".join(
        await dispatch_command(event("/help", DM), DM, Store(), access=Access.ADMIN)
    )
    help_group = "\n".join(
        await dispatch_command(event("/help"), GROUP, Store(), access=Access.ALL)
    )
    assert "/ping" in help_dm and "/stats" in help_dm and "/mode" not in help_dm
    assert "/rating" in help_group and "/mode" not in help_group
    assert "change_name" not in help_dm + help_group

    effect = AsyncMock(return_value=())
    effect.authorize_owner = AsyncMock(return_value=False)
    rename = event("/CHANGE_NAME New name", DM)
    assert "нет прав" in (await dispatch_command(rename, DM, Store(), access=Access.ADMIN,
                                                command_effect=effect))[0]
    effect.assert_not_awaited()
    effect.authorize_owner.return_value = True
    assert await dispatch_command(
        rename, DM, Store(), access=Access.ADMIN, command_effect=effect,
    ) == ()
    parsed, called_event, chat = effect.await_args.args
    assert (parsed.name, parsed.args, called_event, chat) == ("change_name", "New name", rename, DM)


async def test_rating_gate_precedes_parse_and_preview_hook_keeps_raw_text_private():
    effect = AsyncMock(return_value=("Результат",))
    effect.rating_lookup_enabled = AsyncMock(return_value=False)

    async def dispatch(text, access=Access.ALL):
        return await dispatch_command(
            event(text), GROUP, Store(), access=access, command_effect=effect,
        )

    assert "отключили просмотр" in (await dispatch("/rating malformed target"))[0]
    effect.assert_not_awaited()
    effect.rating_lookup_enabled.return_value = True
    assert "Чей рейтинг показать?" in (await dispatch("/rating malformed target"))[0]
    effect.assert_not_awaited()
    assert await dispatch("/rating 17") == ("Результат",)
    assert effect.await_args.args[0].args == TargetArgs(UserRef("vk", 17))

    effect.return_value = render_check(Verdict(
        42, VerdictAction.REVIEW,
        (Finding(rule_id="untrusted_rule", category=Category.SPAM, severity=Severity.MEDIUM,
                 score=42, title="PRIVATE_TITLE", action_hint=ActionHint.REVIEW, detector="stub"),),
    ))
    output = "\n".join(await dispatch("/check PRIVATE_INPUT", Access.AUDITOR))
    assert effect.await_args.args[0].args == "PRIVATE_INPUT"
    assert "42" in output and "PRIVATE" not in output and "untrusted_rule" not in output


async def test_invalid_scope_and_unwired_commands_consume_safely():
    incoming = event("/kick 12345")
    assert await dispatch_command(incoming, GROUP, Store(), access=Access.MODERATOR) == (
        commands.UNAVAILABLE,
    )
    effect = AsyncMock(return_value=("leak",))
    for forged in (replace(incoming, bot_id=99), replace(incoming, chat_id=DM.chat_id)):
        assert await dispatch_command(forged, GROUP, Store(), access=Access.ADMIN,
                                      command_effect=effect) == ()
    effect.assert_not_awaited()


def test_plain_output_uses_utf16_and_neutralizes_vk_mentions():
    emoji = "👩🏿‍💻"
    pages = render_plain(("первый абзац", "а" * 4094 + emoji * 3, "[id12|notify]\u202e"))
    assert all(len(page.encode("utf-16-le")) // 2 <= 4096 for page in pages)
    assert all(not page.startswith("\u200d") and not page.endswith("\u200d") for page in pages)
    text = "\n".join(pages)
    assert text.count(emoji) == 3
    assert "［id12|notify]" in text and "\u202e" not in text
