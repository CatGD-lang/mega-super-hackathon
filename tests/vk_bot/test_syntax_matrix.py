"""Golden syntax cases from VK_PLAN §5; parsing is not proof of provider effects."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.commands import SPEC_FLAG, Access, Scope, get_spec
from app.db.vk_storage.scoped import MessageRef, UserRef
from app.vk.domain import commands
from app.vk.domain.buttons import ButtonRegistry
from app.vk.domain.commands import (
    ExportArgs,
    MessageArgs,
    NickTarget,
    RatingSetting,
    SanctionArgs,
    TargetArgs,
    dispatch_command,
    match_command,
    parse_arguments,
)
from app.vk.domain.effects import EffectCapabilities, SanctionExecutor, SanctionIntent
from app.vk.domain.logs import NO_LOG_ROUTE
from app.vk.domain.membership import Directory
from app.vk.domain.router import Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.domain.settings import SettingsChange, StopwordArgs
from app.vk.transport.events import IncomingMessage, Quote, normalize_batch

from .test_commands import DM, GROUP, Store, event
from .test_local_modes import pending, sql
from .test_runner import PEER, ingest, install_router, message, runtime
from .test_settings import run
from .test_settings import setup as setup

USER = UserRef("vk", 42)
MANUAL_USER = UserRef("vk", 12345)
REPLY_USER = UserRef("vk", 16)
NICK = NickTarget("Some_42")
REPLY = Quote(16, "quoted text", GROUP.native_peer_id, 23)
FOREIGN = Quote(16, "foreign quote", GROUP.native_peer_id + 1, 23)
COMMUNITY = Quote(-16, "community quote", GROUP.native_peer_id, 23)
MESSAGE = MessageRef(GROUP, 23)
DAY = 86400


def rows(*cases):
    return [pytest.param(*case, id=row) for row, *case in cases]


def setting(**fields):
    return SettingsChange(tuple(fields.items()))


def parse(text, *, reply=None, chat=GROUP, shortname=None):
    matched = match_command(text, shortname)
    assert matched is not None, text
    return parse_arguments(matched, event(text, chat, reply=reply), chat)


@pytest.mark.parametrize(("text", "name", "expected"), rows(
    ("S01", "/lastlog 6", "lastlog", 6),
    ("S02", "!lastlog 6", "lastlog", 6),
    ("S03", ".lastlog 6", "lastlog", 6),
    ("S04-canonical", "/LaStLoG 6", "lastlog", 6),
    ("S04-alias", "/ПиНг", "ping", None),
    ("S05-own", "/lastlog@ShIeLd 6", "lastlog", 6),
))
def test_command_matching(text, name, expected):
    result = parse(text, shortname="shield")
    assert result.spec is get_spec(name)
    assert result.args == expected


@pytest.mark.parametrize("text", rows(
    ("S05-foreign", "/lastlog@other 6"),
    ("S05-empty", "/lastlog@ 6"),
))
def test_foreign_or_missing_bot_suffix_is_not_a_command(text):
    assert match_command(text, "shield") is None


@pytest.mark.parametrize(("text", "expected"), rows(
    ("S08-min", "/rating 1", TargetArgs(UserRef("vk", 1))),
    ("S08-max", "/rating 4503599627370495", TargetArgs(UserRef("vk", 4503599627370495))),
    ("S09-nick", "/rating @Some_42", TargetArgs(NICK)),
    ("S09-nick-max", "/rating @" + "x" * 32, TargetArgs(NickTarget("x" * 32))),
    ("S09-mention-hint", "/rating [id42|Not the identity]", TargetArgs(USER)),
    ("S11", "/ratingsettings", RatingSetting()),
    ("S12", "/ratingsettings lookup on", RatingSetting("lookup", True)),
    ("S13", "/ratingsettings lookup off", RatingSetting("lookup", False)),
    ("S14", "/ratingsettings join on", RatingSetting("join", True)),
    ("S15", "/ratingsettings join off", RatingSetting("join", False)),
    ("S16", "/check a  sample\nmessage", "a  sample\nmessage"),
    ("S17", "/lastlog", 5),
    ("S18-decimal", "/lastlog ٠٨", 8),
    ("S18-clamp-low", "/lastlog 0", 1),
    ("S18-clamp-high", "/lastlog 999", 20),
    ("S19", "/wl", TargetArgs(operation="list")),
    ("S20", "/wl list", TargetArgs(operation="list")),
    ("S21", "/wl add 42", TargetArgs(USER, "add")),
    ("S22", "/wl remove @Some_42", TargetArgs(NICK, "remove")),
    ("S23-signed", "/wl add -16", TargetArgs(UserRef("vk", -16), "add")),
    ("S24", "/mode", setting()),
    ("S25", "/mode off", setting(mode="off")),
    ("S26", "/mode review", setting(mode="review")),
    ("S27", "/mode auto", setting(mode="auto")),
    ("S28", "/threshold", setting()),
    ("S29-bounds", "/threshold 0 100", setting(review_threshold=0, block_threshold=100)),
    ("S30", "/muteduration", setting()),
    ("S31", "/muteduration 2 часа 5 минут", setting(mute_duration=7500)),
    ("S32", "/muteduration 0", setting(mute_duration=0)),
    ("S33", "/muteduration off", setting(mute_duration=0)),
    ("S34", "/muteduration нет", setting(mute_duration=0)),
    ("S35", "/muteduration бессрочно", setting(mute_duration=0)),
    ("S36", "/muteduration навсегда", setting(mute_duration=0)),
    ("S37", "/banduration", setting()),
    ("S38", "/banduration 366д", setting(ban_duration=366 * DAY)),
    ("S39", "/banduration 0", setting(ban_duration=0)),
    ("S40", "/banduration off", setting(ban_duration=0)),
    ("S41", "/banduration нет", setting(ban_duration=0)),
    ("S42", "/banduration бессрочно", setting(ban_duration=0)),
    ("S43", "/banduration навсегда", setting(ban_duration=0)),
    ("S44", "/editpolicy", setting()),
    ("S45", "/editpolicy ignore", setting(edit_policy="ignore")),
    ("S46", "/editpolicy игнор", setting(edit_policy="ignore")),
    ("S47", "/editpolicy не   проверять", setting(edit_policy="ignore")),
    ("S48", "/editpolicy reanalyze", setting(edit_policy="reanalyze")),
    ("S49", "/editpolicy проверять", setting(edit_policy="reanalyze")),
    ("S50", "/editpolicy delete", setting(edit_policy="delete")),
    ("S51", "/editpolicy удалять", setting(edit_policy="delete")),
))
def test_rating_logs_whitelist_and_settings_syntax(text, expected):
    assert parse(text).args == expected


@pytest.mark.parametrize(("text", "quote", "expected"), rows(
    ("S10-priority", "/rating 42", REPLY, TargetArgs(REPLY_USER)),
    ("S10-foreign", "/rating 42", FOREIGN, TargetArgs(USER)),
    ("S10-community", "/rating 42", COMMUNITY, TargetArgs(USER)),
    ("S23-priority", "/wl remove @Some_42", COMMUNITY, TargetArgs(UserRef("vk", -16), "remove")),
    ("S52-priority", "/mute 2h 12345", REPLY, SanctionArgs(REPLY_USER, 7200, "12345")),
    ("S52-foreign", "/mute 2h 12345", FOREIGN, SanctionArgs(MANUAL_USER, 7200)),
    ("S53-mention-span", "/ban [id42|Someone else] 2h why", None, SanctionArgs(USER, 7200, "why")),
    ("S54", "/mute 12345", None, SanctionArgs(MANUAL_USER)),
    ("S55", "/mute @Some_42", None, SanctionArgs(NICK)),
    ("S56", "/mute 12345 <b>  " + "x" * 220, None,
     SanctionArgs(MANUAL_USER, reason="<b> " + "x" * 196)),
    ("S57-before", "/mute 1д2h 12345", None, SanctionArgs(MANUAL_USER, 93600)),
    ("S57-after", "/mute 12345 1д 2h", None, SanctionArgs(MANUAL_USER, 93600)),
    ("S57-indefinite", "/mute", REPLY, SanctionArgs(REPLY_USER)),
    ("S58", "/unmute 42", None, TargetArgs(USER)),
    ("S59-before", "/ban 1д2h 12345", None, SanctionArgs(MANUAL_USER, 93600)),
    ("S59-after", "/ban 12345 1д 2h", None, SanctionArgs(MANUAL_USER, 93600)),
    ("S59-indefinite", "/ban", REPLY, SanctionArgs(REPLY_USER)),
    ("S60", "/unban @Some_42", None, TargetArgs(NICK)),
    ("S61", "/kick [id42|label]", None, SanctionArgs(USER)),
    ("S62", "/kick 12345 repeated   spam", None, SanctionArgs(MANUAL_USER, reason="repeated spam")),
    ("S63", "/warn", REPLY, SanctionArgs(REPLY_USER)),
    ("S64", "/warn 12345 repeated spam", None, SanctionArgs(MANUAL_USER, reason="repeated spam")),
    ("S65", "/unwarn", REPLY, TargetArgs(REPLY_USER)),
    ("S66", "/dm", REPLY, MessageArgs(MESSAGE)),
    ("S67", "/report", REPLY, MessageArgs(MESSAGE)),
    ("S68", "/report two\n  words", REPLY, MessageArgs(MESSAGE, "two words")),
    ("S69", "/pin", REPLY, MessageArgs(MESSAGE)),
    ("S70", "/npin", REPLY, MessageArgs(MESSAGE)),
    ("S71", "/unpin", REPLY, MessageArgs(MESSAGE)),
    ("S72", "/unpin", None, MessageArgs()),
    ("S104-reply", "/un", REPLY, TargetArgs(REPLY_USER)),
    ("S104-id", "/un 42", None, TargetArgs(USER)),
    ("S104-mention", "/un [id42|label]", None, TargetArgs(USER)),
    ("S105", "/staffadd moderator 42", None, TargetArgs(USER, "moderator")),
    ("S106", "/staffadd mod 42", None, TargetArgs(USER, "moderator")),
    ("S107", "/staffadd модератор 42", None, TargetArgs(USER, "moderator")),
    ("S108", "/staffadd модер 42", None, TargetArgs(USER, "moderator")),
    ("S109", "/staffadd auditor 42", None, TargetArgs(USER, "auditor")),
    ("S110", "/staffadd aud 42", None, TargetArgs(USER, "auditor")),
    ("S111", "/staffadd аудитор 42", None, TargetArgs(USER, "auditor")),
    ("S112-reply", "/staffadd aud", REPLY, TargetArgs(REPLY_USER, "auditor")),
    ("S112-mention", "/staffadd [id42|mod in label] aud", None, TargetArgs(USER, "auditor")),
    ("S112-nick", "/staffadd mod @Some_42", None, TargetArgs(NICK, "moderator")),
    ("S113-reply", "/staffdel", REPLY, TargetArgs(REPLY_USER)),
    ("S113-id", "/staffdel 42", None, TargetArgs(USER)),
    ("S113-mention", "/staffdel [id42|label]", None, TargetArgs(USER)),
    ("S113-nick", "/staffdel @Some_42", None, TargetArgs(NICK)),
    ("S120", "/me", None, TargetArgs()),
    ("S121", "/me [id42|label]", None, TargetArgs(USER)),
    ("S122-reply", "/status", REPLY, TargetArgs(REPLY_USER)),
    ("S122-id", "/status 42", None, TargetArgs(USER)),
    ("S122-nick", "/status @Some_42", None, TargetArgs(NICK)),
    ("S122-mention", "/status [id42|label]", None, TargetArgs(USER)),
))
def test_target_and_reply_syntax(text, quote, expected):
    assert parse(text, reply=quote).args == expected


@pytest.mark.parametrize(("text", "expected"), rows(
    ("S73", "/warnlimit", setting()),
    ("S74-min", "/warnlimit 1", setting(max_warnings=1)),
    ("S74-max", "/warnlimit 20", setting(max_warnings=20)),
    ("S75", "/warnaction", setting()),
    ("S76-default-term", "/warnaction mute", setting(limit_action="mute", limit_duration=0)),
    ("S76-explicit-term", "/warnaction mute 1h", setting(limit_action="mute", limit_duration=3600)),
    ("S77", "/warnaction kick", setting(limit_action="kick", limit_duration=0)),
    ("S78-default-term", "/warnaction ban", setting(limit_action="ban", limit_duration=0)),
    ("S78-explicit-term", "/warnaction ban 1d", setting(limit_action="ban", limit_duration=DAY)),
    ("S79", "/warnaction default", setting(limit_action=None, limit_duration=0)),
    ("S80", "/warnaction reset", setting(limit_action=None, limit_duration=0)),
    ("S81", "/warnaction сброс", setting(limit_action=None, limit_duration=0)),
    ("S82", "/warnaction умолчание", setting(limit_action=None, limit_duration=0)),
    ("S83", "/unmuteall 2h", 7200),
    ("S84", "/unbanall 2h", 7200),
    ("S85", "/rollback 1d2h", 93600),
    ("S86", "/ro", None),
    ("S87", "/ro 1m", 60),
    ("S88", "/kickall", 3600),
    ("S89", "/kickall 2h 30m", 9000),
    ("S90", "/stopword", StopwordArgs("list")),
    ("S91", "/stopword list", StopwordArgs("list")),
    ("S92", "/stopword список", StopwordArgs("list")),
    ("S93", "/stopword add СПАМ", StopwordArgs("add", "СПАМ")),
    ("S94", "/stopword добавить спам", StopwordArgs("add", "спам")),
    ("S95", "/stopword del СПАМ", StopwordArgs("remove", "СПАМ")),
    ("S96", "/stopword remove спам", StopwordArgs("remove", "спам")),
    ("S97", "/stopword rm спам", StopwordArgs("remove", "спам")),
    ("S98", "/stopword удалить спам", StopwordArgs("remove", "спам")),
    ("S99", "/stopword убрать спам", StopwordArgs("remove", "спам")),
    ("S100", "/stopword weight", StopwordArgs("weight")),
    ("S101-min", "/stopword weight 1", StopwordArgs("weight", score=1)),
    ("S101-max", "/stopword weight 100", StopwordArgs("weight", score=100)),
    ("S102", "/stopword вес", StopwordArgs("weight")),
    ("S103", "/stopword вес 42", StopwordArgs("weight", score=42)),
    ("S115", "/setrules <b>Будьте вежливы</b>", "<b>Будьте вежливы</b>"),
    ("S116", "/setrules off", None),
    ("S117", "/setrules clear", None),
    ("S118", "/setrules выкл", None),
    ("S119", "/setrules сброс", None),
    ("S123", "/setlog 2000000042", 2000000042),
    ("S125", "/queue", 1),
    ("S126", "/queue 1234567 ignored", 123456),
    ("S127", "/case 123456789012345678 ignored", 123456789012345678),
    ("S128", "/case #42 ignored", 42),
    ("S129", "/export", ExportArgs(7 * DAY, 5000)),
    ("S130-min", "/export 1", ExportArgs(DAY, 5000)),
    ("S130-max", "/export 0090", ExportArgs(90 * DAY, 5000)),
    ("S131-hours", "/export 36h", ExportArgs(129600, 5000)),
    ("S131-weeks", "/export 2w", ExportArgs(14 * DAY, 5000)),
    ("S131-max", "/export 90d", ExportArgs(90 * DAY, 5000)),
))
def test_warning_stopword_window_and_utility_syntax(text, expected):
    assert parse(text).args == expected


@pytest.mark.parametrize(("unit", "seconds"), [
    pytest.param(unit, seconds, id=f"S31-{unit}")
    for units, seconds in (
        ("m min м мин минут минуты минута", 60), ("h ч час часа часов", 3600),
        ("d д дн день дня дней", DAY), ("w н нед неделя недели недель", 7 * DAY),
    )
    for unit in units.split()
])
def test_duration_vocabulary(unit, seconds):
    assert parse(f"/muteduration 1 {unit}").args == setting(mute_duration=seconds)
    assert parse(f"/mute 12345 1{unit}").args == SanctionArgs(MANUAL_USER, seconds)


@pytest.mark.parametrize(("text", "quote"), rows(
    ("S08-zero", "/rating 0", None),
    ("S08-limit", "/rating 4503599627370496", None),
    ("S08-width", "/rating 00000000000000001", None),
    ("S08-unicode", "/rating ٤٢", None),
    ("S09-trailing", "/rating [id42|label] extra", None),
    ("S09-invalid-nick", "/rating @not-a-nick", None),
    ("S09-long-nick", "/rating @" + "x" * 33, None),
    ("S10-invalid-explicit", "/rating bad target", REPLY),
    ("S16-empty", "/check", None),
    ("S18-invalid", "/lastlog -1", None),
    ("S21-missing-target", "/wl add", None),
    ("S20-extra", "/wl list extra", None),
    ("S27-unknown-mode", "/mode unknown", None),
    ("S29-equal", "/threshold 10 10", None),
    ("S29-inverted", "/threshold 90 10", None),
    ("S29-negative", "/threshold -1 100", None),
    ("S29-too-high", "/threshold 0 101", None),
    ("S31-zero-term", "/muteduration 0m", None),
    ("S38-too-long", "/banduration 367d", None),
    ("S54-short", "/mute 42", None),
    ("S57-detached", "/mute 12345 2 h", None),
    ("S57-duplicate-unit", "/mute 12345 1h 2часа", None),
    ("S58-duration", "/unmute 1h", REPLY),
    ("S59-unknown-unit", "/ban 12345 2x", None),
    ("S60-missing-target", "/unban", FOREIGN),
    ("S66-no-reply", "/dm", None),
    ("S66-foreign", "/dm", FOREIGN),
    ("S67-no-reply", "/report private reason", None),
    ("S69-no-reply", "/pin", None),
    ("S70-no-reply", "/npin", None),
    ("S71-foreign", "/unpin", FOREIGN),
    ("S74-zero", "/warnlimit 0", None),
    ("S74-too-high", "/warnlimit 21", None),
    ("S74-unicode", "/warnlimit ٢", None),
    ("S77-extra", "/warnaction kick 1h", None),
    ("S79-extra", "/warnaction default 1h", None),
    ("S80-extra", "/warnaction reset 1h", None),
    ("S81-extra", "/warnaction сброс 1h", None),
    ("S82-extra", "/warnaction умолчание 1h", None),
    ("S83-missing", "/unmuteall", None),
    ("S83-extra", "/unmuteall 2h extra", None),
    ("S84-missing", "/unbanall", None),
    ("S85-missing", "/rollback", None),
    ("S89-invalid", "/kickall forever", None),
    ("S93-no-word", "/stopword add", None),
    ("S112-extra", "/staffadd mod 42 43", REPLY),
    ("S113-extra", "/staffdel 42 43", REPLY),
    ("S115-unsafe-markup", "/setrules <script>no</script>", None),
    ("S115-too-long", "/setrules " + "x" * 2001, None),
    ("S122-no-target", "/status", None),
    ("S123-self", f"/setlog {GROUP.native_peer_id}", None),
    ("S123-dm", "/setlog 42", None),
    ("S124-public-name", "/setlog @wall", None),
    ("S126-invalid", "/queue -1", None),
    ("S127-width", "/case 1234567890123456789", None),
    ("S128-empty", "/case #", None),
    ("S130-zero", "/export 0", None),
    ("S130-width", "/export 00007", None),
    ("S130-too-long", "/export 91", None),
    ("S131-too-long", "/export 90d1m", None),
))
def test_bad_arguments_are_refused(text, quote):
    with pytest.raises(ValueError):
        parse(text, reply=quote)


@pytest.mark.parametrize(("raw", "expected"), rows(
    ("S132-min", " Ж ", "Ж"),
    ("S132-max", "x" * 64, "x" * 64),
    ("S132-normalize", " \tЩит  VK\t ", "Щит  VK"),
    ("S132-empty", " ", None),
    ("S132-too-long", "x" * 65, None),
    ("S132-nonprintable", "Щит\x00VK", None),
    ("S132-tab", "Щит\tVK", None),
))
def test_branding_name_in_its_dm_scope(raw, expected):
    text = f"/change_name {raw}"
    if expected is None:
        with pytest.raises(ValueError):
            parse(text, chat=DM)
    else:
        parsed = parse(text, chat=DM)
        assert parsed.spec.scope is Scope.PRIVATE
        assert parsed.args == expected


async def test_S06_registry_metadata_gates_role_scope_and_throttle(monkeypatch):
    assert SPEC_FLAG == "command_spec"
    spec = match_command("/mode off").spec
    assert spec is get_spec("mode")
    assert (spec.access, spec.scope) == (Access.ADMIN, Scope.GROUP)
    store = Store()
    now = [10.0]
    monkeypatch.setattr(commands, "monotonic", lambda: now[0])
    write = AsyncMock(return_value=("saved",))

    async def call(chat, access, text="/mode off"):
        return await dispatch_command(
            event(text, chat), chat, store, access=access, local_write=write,
        )

    assert await call(DM, Access.ADMIN) == (commands.GROUP_ONLY,)
    assert await call(GROUP, Access.MODERATOR) == (commands.ACCESS_DENIED,)
    assert await call(GROUP, Access.ADMIN) == ()
    write.assert_not_awaited()
    now[0] += 60
    reply = await call(GROUP, Access.ADMIN, "/mode off --command_spec")
    assert "Выберите режим" in reply[0]
    write.assert_not_awaited()
    now[0] += 60
    assert await call(GROUP, Access.ADMIN) == ("saved",)
    assert write.await_args.args[0].args == setting(mode="off")


async def test_S07_rating_switch_precedes_target_usage():
    incoming = event("/rating", reply=FOREIGN)
    effect = AsyncMock()
    enabled = AsyncMock(return_value=False)
    assert await dispatch_command(
        incoming, GROUP, Store(), access=Access.ALL, rating_lookup=enabled, command_effect=effect,
    ) == ("В этом чате отключили просмотр рейтинга через /rating.",)
    enabled.assert_awaited_once_with(incoming, GROUP)
    enabled.return_value = True
    reply = await dispatch_command(
        incoming, GROUP, Store(), access=Access.ALL, rating_lookup=enabled, command_effect=effect,
    )
    assert "Чей рейтинг показать?" in reply[0]
    effect.assert_not_awaited()


@pytest.mark.parametrize("kind", rows(
    ("S52-service", "service"), ("S52-forwarded", "forwarded"),
))
def test_wire_quotes_are_not_actionable(kind):
    text = "/mute 12345"
    quote = {"peer_id": GROUP.native_peer_id, "from_id": 16, "conversation_message_id": 23,
             "text": "quoted"}
    fields = {"peer_id": GROUP.native_peer_id, "from_id": 7, "conversation_message_id": 47,
              "date": 100, "text": text}
    if kind == "service":
        fields["reply_message"] = {**quote, "action": {"type": "chat_title_update"}}
    else:
        fields["fwd_messages"] = [quote]
    delivery, = normalize_batch(
        [{"type": "message_new", "group_id": GROUP.bot_id, "object": {"message": fields}}],
        group_id=GROUP.bot_id, generation=1, from_ts="1", to_ts="2",
    )
    msg = delivery.event
    assert isinstance(msg, IncomingMessage)
    normalized_quote = msg.reply if kind == "service" else msg.forwards[0]
    assert normalized_quote is not None
    assert (normalized_quote.native_peer_id, normalized_quote.cmid) == (None, None)
    assert parse_arguments(match_command(text), msg, GROUP).args == SanctionArgs(MANUAL_USER)
    with pytest.raises(ValueError):
        parse_arguments(match_command("/dm"), msg, GROUP)


@pytest.fixture
async def routed(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        monkeypatch.setattr(commands, "monotonic", workers.clock)
        install_router(path, workers)
        chat = await workers.store.allocate_chat(PEER, "conversation")
        sql(path, "INSERT INTO portal_orgs VALUES (9,15,'syntax fixture',100,'vk')")
        sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
        yield path, workers, chat


def members(workers, *, ids=(16,), nickname=None, profile=None):
    fallback = workers.client.call
    lookups = []

    async def call(method, params):
        if method == "messages.getConversationMembers":
            assert params["peer_id"] == PEER
            items = [{"member_id": 15, "is_admin": True}, {"member_id": -7, "is_admin": True}]
            items.extend(
                {"member_id": uid, "is_admin": False, "is_owner": False, "can_kick": True}
                for uid in ids
            )
            return {"count": len(items), "items": items}
        if method == "utils.resolveScreenName":
            lookups.append(params)
            return nickname
        if method == "users.get":
            lookups.append(params)
            return profile
        return await fallback(method, params)

    workers.client.call = call
    return lookups


async def route(path, workers, text, *, reply=None):
    workers.clock.now += 3
    previous = len(pending(path))
    incoming = message(text=text, cmid=int(workers.clock.now), reply=reply)
    claim = await ingest(workers, incoming, str(incoming.cmid))
    await workers.handle(claim)
    assert not await workers.inbox.owns_claim(claim)
    # Keep replies local: no live VK API or delivery is needed for these goldens.
    return [body["message"] for _, _, body in pending(path)[previous:] if "message" in body]


@pytest.mark.parametrize(("present", "expected"), rows(
    ("S09-current-member", True, "📊 Рейтинг нарушений · VK ID 16"),
    ("S09-unconfirmed-nick", False, commands.NOT_FOUND),
))
async def test_rating_nickname_requires_current_chat_membership(routed, present, expected):
    path, workers, _ = routed
    lookups = members(
        workers, ids=(16,) if present else (), nickname={"type": "user", "object_id": 16},
    )
    answer, = await route(path, workers, "/rating @Some_42")
    assert answer.splitlines()[0] == expected
    assert lookups == [{"screen_name": "Some_42"}]


async def test_S08_rating_accepts_documented_upper_id_bound(routed):
    path, workers, _ = routed
    members(workers)
    answer, = await route(path, workers, "/rating 4503599627370495")
    assert answer.startswith("📊 Рейтинг нарушений · VK ID 4503599627370495"), answer


@pytest.mark.parametrize(("text", "quote"), [
    pytest.param("/rating [id16|Unverified]", None, id="S09-unconfirmed-mention"),
    pytest.param("/rating 42", Quote(16, "unconfirmed", PEER, 5), id="S10-unconfirmed-reply"),
])
async def test_rating_does_not_score_unconfirmed_reply_or_mention(routed, text, quote):
    path, workers, _ = routed
    members(workers, ids=(42,))
    answer, = await route(path, workers, text, reply=quote)
    assert answer == commands.NOT_FOUND


async def test_S11_S14_rating_settings_disclose_unavailable_join_delivery(routed):
    path, workers, _ = routed
    members(workers)
    answer, = await route(path, workers, "/ratingsettings")
    assert "Просмотр через /rating: включён" in answer
    assert "при первом вступлении: выключен" in answer
    answer, = await route(path, workers, "/ratingsettings join on")
    assert "Показ при первом вступлении: включён" in answer
    assert "не поддерживается" in answer


async def test_S115_rules_are_rendered_as_vk_plain_text(routed):
    path, workers, _ = routed
    members(workers)
    answer, = await route(path, workers, '/setrules <b>Текст</b> и <a href="https://example.com">ссылка</a>')
    assert "Правила опубликованы" in answer
    answer, = await route(path, workers, "/rules")
    assert "Текст и ссылка (https://example.com)" in answer
    assert "<b>" not in answer and "<a " not in answer


@pytest.mark.parametrize(("content", "state"), rows(
    ("S114-empty-state", None, "правил нет"),
    ("S114-published-state", "Текст", "правила опубликованы"),
))
async def test_setrules_usage_includes_current_state(routed, content, state):
    path, workers, _ = routed
    members(workers)
    if content:
        answer, = await route(path, workers, f"/setrules {content}")
        assert "Правила опубликованы" in answer
    answer, = await route(path, workers, "/setrules")
    assert "Как опубликовать правила чата" in answer and state in answer.casefold(), answer


@pytest.fixture
def manual_router(routed):
    path, workers, _ = routed
    members(workers)
    directory = Directory(workers.client, workers.store, clock=workers.clock)
    executor = SanctionExecutor(
        workers.client, workers.store, workers.operations, directory=directory, clock=workers.clock,
        capabilities=lambda _: EffectCapabilities(
            delete_for_all=True, full_message_stream=True, kick=True, verified_join_stream=True,
        ),
    )
    workers.handler = Router(
        workers.store, directory, None, None, ButtonRegistry(bot_id=7),
        manual_sanctions=ManualSanctions(path, directory, executor, clock=workers.clock),
    )


@pytest.mark.parametrize("reply", rows(
    ("S71-closed-capability", Quote(16, "pin", PEER, 5)),
    ("S72-closed-capability", None),
))
async def test_unpin_refuses_without_proven_effect_scope(routed, manual_router, reply):
    path, workers, _ = routed
    answer, = await route(path, workers, "/unpin", reply=reply)
    if reply is not None:
        assert answer.startswith("VK API не позволяет открепить конкретное сообщение")
    else:
        assert answer == commands.EFFECT_DISABLED
    assert not sql(path, "SELECT 1 FROM vk_operations WHERE method <> 'messages.send'")


async def test_S53_manual_mention_hint_does_not_bypass_membership(routed, manual_router):
    path, workers, chat = routed
    answer, = await route(path, workers, "/mute [id42|Known Member] 2m")
    assert "Не удалось подтвердить" in answer
    assert not await workers.store.active_punishments(chat, USER, kinds=("mute",), now=103)


@pytest.mark.parametrize("name", rows(
    ("S57-omitted-term", "mute"), ("S59-omitted-term", "ban"),
))
async def test_omitted_term_is_indefinite_even_with_finite_default(routed, manual_router, name):
    path, workers, chat = routed
    await workers.store.update_chat(chat, mute_duration=180, ban_duration=180)
    await route(path, workers, f"/{name}", reply=Quote(16, "quoted", PEER, 5))
    if name == "mute":
        mute, = await workers.store.active_punishments(chat, REPLY_USER, kinds=("mute",), now=103)
        assert mute.until is None, mute.until
    else:
        claimed = await workers.operations.claim(7, ttl_seconds=1, method="messages.removeChatUser")
        assert claimed is not None
        intent = SanctionIntent.recover(claimed.operation)
        assert intent is not None
        assert intent.ban_until == 0, intent.ban_until


async def test_S62_kick_wire_has_no_reason(routed, manual_router):
    path, workers, _ = routed
    await route(path, workers, "/kick fixture   private reason", reply=Quote(16, "quoted", PEER, 5))
    group, peer, params = next(row for row in pending(path) if "member_id" in row[2])
    assert (group, peer, params) == (7, PEER, {"chat_id": PEER - 2_000_000_000, "member_id": 16})


async def test_S62_kick_retains_reason_in_local_audit(routed, manual_router):
    path, workers, chat = routed
    await route(path, workers, "/kick fixture   private reason", reply=Quote(16, "quoted", PEER, 5))
    row, = await workers.store.recent_events(chat)
    assert row.action == "manual:kick_pending"
    assert sql(path, "SELECT text FROM incident_texts WHERE platform='vk' AND event_id=?",
               (row.id,)) == [("fixture private reason",)]


async def test_S21_S22_whitelist_repeats_are_distinct(setup):
    store, chat, other, foreign = setup
    assert "добавлен" in await run(store, chat, "/wl add -16")
    assert "уже" in await run(store, chat, "/wl add -16")
    assert not await other.list_whitelist(foreign)
    assert "удалён" in await run(store, chat, "/wl remove -16")
    assert "В белом списке нет участника" in await run(store, chat, "/wl remove -16")


@pytest.mark.parametrize("text", rows(
    ("S101-zero", "/stopword weight 0"),
    ("S101-too-high", "/stopword weight 101"),
    ("S103-too-high", "/stopword вес 101"),
))
async def test_stopword_weight_refused_by_service(setup, text):
    store, chat, _, _ = setup
    before = await store.list_filters(chat)
    assert "Введите целую оценку" in await run(store, chat, text)
    assert await store.list_filters(chat) == before


async def test_S125_S126_queue_default_page_and_service_clamp(setup):
    store, chat, _, _ = setup
    for idx in range(11):
        await store.add_event(
            chat, verdict="review", action="review", message=MessageRef(chat, idx + 1), now=100,
        )
    assert "11 · стр. 1/2" in await run(store, chat, "/queue")
    assert "11 · стр. 1/2" in await run(store, chat, "/queue 0")
    assert "11 · стр. 2/2" in await run(store, chat, "/queue 1234567 ignored")


@pytest.mark.parametrize("form", rows(("S127-scoped", "{}"), ("S128-scoped", "#{}")))
async def test_case_lookup_ignores_trailing_text_and_respects_scope(setup, form):
    store, chat, other, foreign = setup
    own = await store.add_event(chat, verdict="review", action="review", now=100)
    unrelated = await other.add_event(foreign, verdict="review", action="review", now=100)
    assert f"№ {own} ·" in await run(store, chat, f"/case {form.format(own)} ignored")
    assert "не найден" in await run(store, chat, f"/case {form.format(unrelated)} ignored")


@pytest.mark.parametrize(("target", "expected"), rows(
    ("S123-unavailable-peer", "2000000042", NO_LOG_ROUTE),
    ("S124-no-channel-fallback", "@channel", "Использование: /setlog"),
))
async def test_setlog_refuses_without_accessible_vk_peer(routed, target, expected):
    path, workers, chat = routed
    lookups = members(workers)
    answer, = await route(path, workers, f"/setlog {target}")
    assert answer.startswith(expected)
    assert not lookups
    assert (await workers.store.get_chat(chat)).log_channel_id is None
    assert sql(path, "SELECT method,peer_id FROM vk_operations") == [("messages.send", PEER)]


async def test_S67_S68_report_reason_is_private_and_bounded(routed):
    path, workers, chat = routed
    members(workers)
    reply = Quote(16, "quoted   excerpt", PEER, 5)
    answers = await route(path, workers, "/report private\n  reason " + "x" * 220, reply=reply)
    assert any("Жалоба отправлена." in answer for answer in answers)
    review, = await workers.store.recent_events(chat)
    assert (review.user_id, review.message_id, review.action) == (16, 5, "review")
    stored, = sql(path, "SELECT text FROM incident_texts WHERE event_id=?", (review.id,))
    reason, excerpt = stored[0].splitlines()
    assert reason.startswith("private reason ") and len(reason) == 200
    assert excerpt == "quoted excerpt"
    assert all("private" not in str(params) for _, _, params in pending(path))


async def test_S64_warning_reason_is_saved_in_current_chat(routed):
    path, workers, chat = routed
    members(workers)
    await route(path, workers, "/warn repeated   spam", reply=Quote(16, "quoted", PEER, 5))
    warning, = await workers.store.list_warnings(chat, REPLY_USER, now=103)
    assert warning.reason == "repeated spam"


async def test_S55_manual_nickname_uses_unique_scoped_cache(routed, manual_router):
    path, workers, chat = routed
    lookups = members(workers, profile=[{"id": 16, "screen_name": "some_42"}])
    await workers.store.touch_user(chat, REPLY_USER, username="Some_42", now=100)
    response = await route(path, workers, "/mute @Some_42 2m")
    active = await workers.store.active_punishments(chat, REPLY_USER, kinds=("mute",), now=103)
    assert [row.until for row in active] == [223], response
    assert lookups == [{"user_ids": 16, "fields": "screen_name", "from_group_id": 7}]


@pytest.mark.parametrize("cache", ["ambiguous", "other_peer", "renamed", "left"])
async def test_S55_manual_nickname_checks_cache(routed, manual_router, cache):
    path, workers, chat = routed
    cached_chat = chat
    if cache == "other_peer":
        cached_chat = await workers.store.allocate_chat(PEER + 1, "conversation")
    await workers.store.touch_user(cached_chat, REPLY_USER, username="Some_42", now=100)
    if cache == "ambiguous":
        await workers.store.touch_user(chat, USER, now=100)
        sql(
            path, "UPDATE seen_users SET username=? "
            "WHERE platform='vk' AND chat_id=? AND user_id=?",
            ("some_42", chat.chat_id, USER.user_id),
        )
    profile = [{"id": 16, "screen_name": "Renamed" if cache == "renamed" else "Some_42"}]
    lookups = members(workers, ids=(42,), profile=profile,
                      nickname={"type": "user", "object_id": 42})
    await route(path, workers, "/mute @Some_42 2m")
    assert not await workers.store.active_punishments(chat, REPLY_USER, now=103)
    active = await workers.store.active_punishments(chat, USER, kinds=("mute",), now=103)
    expected_lookup = {"screen_name": "Some_42"}
    profile_lookup = {"user_ids": 16, "fields": "screen_name", "from_group_id": 7}
    if cache == "left":
        assert not active and lookups == [profile_lookup]
    else:
        assert [row.until for row in active] == [223]
        assert lookups == ([profile_lookup, expected_lookup] if cache == "renamed"
                           else [expected_lookup])


def test_S68_report_matches_shared_reason_truncation():
    result = parse("/report " + "x" * 201, reply=REPLY)
    assert result.args.reason == "x" * 199 + "…", repr(result.args.reason)
