"""Independent golden inventory for the C and L matrices of ref/VK_PLAN.md."""

from unittest.mock import AsyncMock

import pytest

from app.commands import Access, implemented_commands
from app.vk.domain import commands as vk

from .test_commands import DM, GROUP, Store, event

# C index is one-based. Order, role and scope are fixed by the plan, not the registry.
# Column 4 supplies an argument that passes the parser to exercise the handler gate.
C = (
    ("start", "all", "*", ""),
    ("help", "all", "*", ""),
    ("ping", "all", "*", ""),
    ("id", "all", "*", ""),
    ("rating", "all", "G", "15"),
    ("ratingsettings", "admin", "G", "lookup off"),
    ("check", "auditor", "*", "sample text"),
    ("stats", "auditor", "*", ""),
    ("settings", "auditor", "G", ""),
    ("lastlog", "auditor", "*", "5"),
    ("wl", "moderator", "G", "list"),
    ("mode", "admin", "G", "review"),
    ("on", "admin", "G", ""),
    ("off", "admin", "G", ""),
    ("threshold", "admin", "G", "40 80"),
    ("muteduration", "admin", "G", "1h"),
    ("banduration", "admin", "G", "1d"),
    ("editpolicy", "admin", "G", "ignore"),
    ("mute", "moderator", "G", "12345 1h"),
    ("unmute", "moderator", "G", "15"),
    ("ban", "moderator", "G", "12345 1d"),
    ("unban", "moderator", "G", "15"),
    ("kick", "moderator", "G", "12345"),
    ("warn", "moderator", "G", "12345"),
    ("unwarn", "moderator", "G", "15"),
    ("dm", "moderator", "G", ""),
    ("report", "all", "G", "reason"),
    ("pin", "moderator", "G", ""),
    ("npin", "moderator", "G", ""),
    ("unpin", "moderator", "G", ""),
    ("unpinall", "moderator", "G", ""),
    ("warnlimit", "admin", "G", "3"),
    ("warnaction", "admin", "G", "kick"),
    ("unmuteall", "admin", "G", "1h"),
    ("unbanall", "admin", "G", "1h"),
    ("rollback", "admin", "G", "1h"),
    ("ro", "moderator", "G", ""),
    ("rooff", "moderator", "G", ""),
    ("kickall", "admin", "G", ""),
    ("kickalloff", "admin", "G", ""),
    ("stopword", "moderator", "G", "list"),
    ("un", "moderator", "G", "15"),
    ("staff", "admin", "G", ""),
    ("staffadd", "admin", "G", "15 moderator"),
    ("staffdel", "admin", "G", "15"),
    ("rules", "all", "G", ""),
    ("setrules", "moderator", "G", "Правила"),
    ("me", "all", "G", ""),
    ("status", "auditor", "G", "15"),
    ("setlog", "moderator", "G", "2000000020"),
    ("testlog", "moderator", "G", ""),
    ("dellog", "moderator", "G", ""),
    ("queue", "auditor", "G", "2"),
    ("case", "auditor", "G", "5"),
    ("export", "admin", "G", "7"),
    ("change_name", "admin", "DM", "Новое имя"),
)
L = (
    (1, "старт"), (2, "помощь"), (2, "справка"), (3, "пинг"), (4, "айди"),
    (5, "рейтинг"), (6, "настрейтинг"), (7, "проверка"), (8, "статистика"), (8, "стата"),
    (9, "настройки"), (10, "журнал"), (11, "белый"), (12, "режим"), (13, "вкл"),
    (14, "выкл"), (15, "порог"), (16, "срокмута"), (17, "срокбана"), (18, "правки"),
    (19, "мут"), (20, "размут"), (21, "бан"), (22, "разбан"), (23, "кик"), (24, "варн"),
    (25, "анварн"), (26, "дел"), (27, "репорт"), (27, "жалоба"), (28, "закреп"),
    (29, "нзакреп"), (30, "откреп"), (31, "открепвсе"), (32, "варнлимит"),
    (33, "варнэкшн"), (34, "размутвсех"), (35, "разбанвсех"), (36, "откат"),
    (37, "тишина"), (38, "тишинаоткл"), (39, "рейд"), (40, "рейдстоп"), (41, "стопслово"),
    (42, "иммунитет"), (43, "штат"), (44, "назначить"), (45, "уволить"), (46, "правила"),
    (47, "правка"), (48, "я"), (49, "статус"), (50, "лог"), (51, "логтест"),
    (52, "логудал"), (53, "очередь"), (54, "случай"), (55, "экспорт"),
)


def test_golden_matrix_is_exact():
    assert {spec.name for spec in implemented_commands()} == {row[0] for row in C[:-1]}
    aliases = {
        word for spec in implemented_commands() for word in spec.words if word != spec.name
    }
    assert aliases == {alias for _, alias in L}


@pytest.mark.parametrize("row", [pytest.param(row, id=f"C{i:02}") for i, row in enumerate(C, 1)])
async def test_vk_command_scope_access_and_help(row, monkeypatch):
    name, level, scope, raw = row
    access = Access[level.upper()]
    chat = DM if scope == "DM" else GROUP
    other = GROUP if chat is DM else DM
    match = vk.match_command(f"/{name.upper()}")
    assert match.spec.name == name and match.spec.access is access

    local = AsyncMock(return_value=("local result",))
    monkeypatch.setattr(vk, "_local", local)
    effect = AsyncMock(return_value=("effect result",))
    owner = AsyncMock(return_value=True)
    portal = AsyncMock(return_value=("start result",))
    lookup = AsyncMock(return_value=True)

    async def dispatch(where, role):
        store = Store()
        store.get_event = AsyncMock(return_value=None)
        quote = vk.Quote(15, "", where.native_peer_id, 41)
        message = event(f"/{name.upper()} {raw}", where, reply=quote)
        return await vk.dispatch_command(
            message, where, store, access=role, command_effect=effect, portal_start=portal,
            rating_lookup=lookup, authorize_owner=owner,
        )

    if scope != "*":
        assert await dispatch(other, Access.ADMIN) == (
            vk.GROUP_ONLY if scope == "G" else vk.PRIVATE_ONLY,
        )
    if access is not Access.ALL:
        lower = max(role for role in Access if role < access)
        assert await dispatch(chat, lower) == (vk.ACCESS_DENIED,)
    assert not any(hook.await_count for hook in (local, effect, portal, owner, lookup))

    # This proves dispatch wiring to local/special paths, not provider side effects.
    response = await dispatch(chat, access)
    assert response and not response[0].startswith("Использование")
    if name not in {"help", "start", "case"}:
        assert response == ("local result",)
        assert local.await_args.args[0].name == name
    for location in (GROUP, DM):
        help_lines = vk._help(access, location)[0].splitlines()
        shown = any(line.startswith((f"/{name} ", f"/{name},")) for line in help_lines)
        assert shown == (name != "change_name" and (scope == "*" or location is chat))


@pytest.mark.parametrize(
    ("command", "alias"), [pytest.param(*row, id=f"L{i:02}") for i, row in enumerate(L, 1)],
)
def test_vk_alias_resolves_to_canonical_plan_row(command, alias):
    canonical = C[command - 1][0]
    for prefix in "/!.":
        match = vk.match_command(f"{prefix}{alias.upper()}@SHIELD ARG", "shield")
        assert match.spec is vk.match_command(f"/{canonical}").spec
        assert match.raw == "ARG"
        assert vk.match_command(f"{prefix}{alias}@another", "shield") is None
