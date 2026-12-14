"""Backend conformance suite: behaviour every store must reproduce.

This module is **not** collected by pytest (it does not match ``test_*.py``).
``tests/test_contract_conformance.py`` runs every check against each available
backend (SQLite always, PostgreSQL when ``SHIELD_PG_DSN`` is set), so a new
PostgreSQL implementation proves parity with the SQLite reference instead of
"looks about right".

Rules for writing a check:

* use an explicit ``now`` (never the wall clock) -- results must be deterministic;
* assert observable behaviour only (returned values, counts, ordering), never
  SQL text or driver specifics;
* keep each check independent: the fixture gives a clean store per test.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

NOW = 1_700_000_000
CHAT = -100_1234_567_890
USER = 555_000_111
OTHER = 555_000_222


async def check_ping(store: Any) -> None:
    assert await store.ping() is True


async def check_chat_get_or_create(store: Any) -> None:
    chat = await store.chats.get_or_create(CHAT, title="Test chat", now=NOW)
    assert chat.chat_id == CHAT
    assert chat.title == "Test chat"
    assert chat.enabled is True
    assert chat.mode == "review"
    assert chat.review_threshold == 30
    assert chat.block_threshold == 70
    assert chat.edit_policy == "reanalyze"
    assert chat.created_at == NOW

    # Second call must not duplicate or reset settings: only a fresh title wins.
    again = await store.chats.get_or_create(CHAT, title="Other", now=NOW + 10)
    assert again.created_at == NOW
    assert again.title == "Other"
    assert again.mode == "review"
    # ... and a call without a title keeps the known one.
    kept = await store.chats.get_or_create(CHAT, now=NOW + 20)
    assert kept.title == "Other"
    assert kept.updated_at == NOW + 20

    assert await store.chats.get(CHAT) is not None
    assert await store.chats.get(CHAT + 1) is None


async def check_chat_update(store: Any) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    updated = await store.chats.update(CHAT, now=NOW + 5, mode="auto", max_warnings=5)
    assert updated is not None
    assert updated.mode == "auto"
    assert updated.max_warnings == 5
    assert updated.updated_at == NOW + 5
    assert await store.chats.update(CHAT + 1, mode="off") is None


async def check_chat_list_enabled(store: Any) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    await store.chats.get_or_create(CHAT + 1, now=NOW)
    await store.chats.update(CHAT + 1, now=NOW, enabled=False)
    enabled = await store.chats.list_enabled()
    assert [chat.chat_id for chat in enabled] == [CHAT]


async def check_filters_roundtrip(store: Any) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    created = await store.filters.upsert(
        CHAT, "links", enabled=False, weight=2.5, threshold=40, options={"allow": ["x.com"]}
    )
    assert created.enabled is False
    assert created.weight == 2.5
    assert created.threshold == 40
    assert created.options == {"allow": ["x.com"]}

    # A second upsert replaces the whole row, options included.
    updated = await store.filters.upsert(
        CHAT, "links", enabled=True, weight=1.0, options={"allow": ["y.com"]}
    )
    assert updated.enabled is True
    assert updated.options == {"allow": ["y.com"]}, "options are replaced, not merged"
    cleared = await store.filters.upsert(CHAT, "links")
    assert cleared.options == {}, "no options means an empty mapping, never stale ones"

    assert await store.filters.get(CHAT, "links") is not None
    assert await store.filters.get(CHAT, "missing") is None
    assert len(await store.filters.list(CHAT)) == 1
    assert await store.filters.delete(CHAT, "links") is True
    assert await store.filters.delete(CHAT, "links") is False


async def check_whitelist(store: Any) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    assert await store.whitelist.add(CHAT, USER, added_by=1, reason="trusted", now=NOW) is True
    # INSERT OR IGNORE semantics: duplicate is not an error, returns False.
    assert await store.whitelist.add(CHAT, USER, now=NOW) is False
    assert await store.whitelist.is_whitelisted(CHAT, USER) is True
    assert await store.whitelist.is_whitelisted(CHAT, OTHER) is False
    entries = await store.whitelist.list(CHAT)
    assert len(entries) == 1
    assert entries[0].reason == "trusted"
    assert await store.whitelist.remove(CHAT, USER) is True
    assert await store.whitelist.remove(CHAT, USER) is False


async def check_warnings_lifecycle(store: Any) -> None:
    first = await store.warnings.add(CHAT, USER, moderator_id=1, reason="spam", now=NOW)
    assert await store.warnings.count_active(CHAT, USER, now=NOW) == 1

    # permanent strike (no ttl)
    await store.warnings.add(CHAT, USER, now=NOW)
    assert await store.warnings.count_active(CHAT, USER, now=NOW) == 2

    # expiring strike: active now, gone later
    await store.warnings.add(CHAT, USER, ttl_seconds=100, now=NOW)
    assert await store.warnings.count_active(CHAT, USER, now=NOW) == 3
    assert await store.warnings.count_active(CHAT, USER, now=NOW + 101) == 2

    active = await store.warnings.list_active(CHAT, USER, now=NOW)
    assert len(active) == 3
    assert {w.id for w in active} >= {first}

    assert await store.warnings.revoke(first, now=NOW) is True
    assert await store.warnings.revoke(first, now=NOW) is False
    assert await store.warnings.count_active(CHAT, USER, now=NOW) == 2

    # reset the counter: revokes only what is still active
    assert await store.warnings.revoke_all_active(CHAT, USER, now=NOW) == 2
    assert await store.warnings.count_active(CHAT, USER, now=NOW) == 0

    # purge removes only expired rows
    assert await store.warnings.purge_expired(now=NOW + 200) == 1


async def check_events(store: Any) -> None:
    findings = [{"rule": "links", "score": 80}]
    event_id = await store.events.add(
        CHAT,
        verdict="block",
        message_id=10,
        user_id=USER,
        score=80,
        findings=findings,
        rule_id="links",
        now=NOW,
    )
    assert event_id > 0

    event = await store.events.get(event_id)
    assert event is not None
    assert event.verdict == "block"
    assert event.score == 80
    assert event.findings == findings, "JSON must round-trip unchanged"
    assert event.action == "none"
    assert event.created_at == NOW

    # Manual decisions are recorded as ``manual:<action>`` and win exactly once:
    # a repeated click must not double-punish.
    assert await store.events.mark_action(event_id, "deleted") is True
    marked = await store.events.get(event_id)
    assert marked.action == "manual:deleted"
    assert await store.events.mark_action(event_id, "banned") is False
    assert (await store.events.get(event_id)).action == "manual:deleted"
    assert await store.events.mark_action(10_000_000, "deleted") is False

    await store.events.add(CHAT, verdict="allow", now=NOW + 5)
    recent = await store.events.recent(chat_id=CHAT, limit=10)
    assert [row.verdict for row in recent] == ["allow", "block"], "newest first"
    assert len(await store.events.recent(limit=1)) == 1


async def check_settings(store: Any) -> None:
    assert await store.settings.get("missing") is None
    assert await store.settings.get("missing", "fallback") == "fallback"
    await store.settings.set("site_url", "https://example.test", now=NOW)
    assert await store.settings.get("site_url") == "https://example.test"
    await store.settings.set("site_url", "https://other.test", now=NOW)
    assert await store.settings.get("site_url") == "https://other.test"
    assert (await store.settings.all())["site_url"] == "https://other.test"


async def check_pending_deletes(store: Any) -> None:
    await store.pending_deletes.add(CHAT, 100, NOW + 60, now=NOW)
    await store.pending_deletes.add(CHAT, 101, NOW + 600, now=NOW)
    due = await store.pending_deletes.list_due(now=NOW + 120)
    assert [(row.chat_id, row.message_id) for row in due] == [(CHAT, 100)]
    assert len(await store.pending_deletes.list_all()) == 2

    # Same (chat, message) is one row: the schedule is rescheduled, not duplicated.
    await store.pending_deletes.add(CHAT, 100, NOW + 900, now=NOW)
    assert len(await store.pending_deletes.list_all()) == 2
    assert await store.pending_deletes.remove(CHAT, 101) is True
    assert await store.pending_deletes.remove(CHAT, 101) is False


async def check_seen_users(store: Any) -> None:
    assert await store.seen_users.touch(CHAT, USER, username="Alice", now=NOW) is True
    assert await store.seen_users.touch(CHAT, USER, username="Alice", now=NOW + 10) is False

    seen = await store.seen_users.get(CHAT, USER)
    assert seen is not None
    assert seen.username == "Alice"
    assert seen.first_seen == NOW
    assert seen.last_seen == NOW + 10
    assert seen.joined_at is None

    # Case-insensitive lookup, as Telegram usernames are case-insensitive.
    assert (await store.seen_users.find_by_username(CHAT, "alice")) is not None
    assert (await store.seen_users.find_by_username(CHAT, "ALICE")) is not None
    assert (await store.seen_users.find_by_username(CHAT, "bob")) is None

    # Re-joining moves joined_at to the latest join, first_seen stays put.
    await store.seen_users.touch(CHAT, USER, username="Alice", joined=True, now=NOW + 20)
    seen = await store.seen_users.get(CHAT, USER)
    assert seen.joined_at == NOW + 20
    assert seen.first_seen == NOW
    await store.seen_users.touch(CHAT, USER, username="Alice", joined=True, now=NOW + 30)
    assert (await store.seen_users.get(CHAT, USER)).joined_at == NOW + 30

    # A plain message never invents joined_at; ``@`` prefixes are stripped.
    await store.seen_users.touch(CHAT, OTHER, username="@Bob", now=NOW)
    other = await store.seen_users.get(CHAT, OTHER)
    assert other.joined_at is None
    assert other.username == "Bob"
    assert (await store.seen_users.find_by_username(CHAT, "bob")) is not None


async def check_punishments(store: Any) -> None:
    mute_id = await store.punishments.add(
        CHAT, USER, "mute", source="auto", until=NOW + 3600, reason="spam", now=NOW
    )
    ban_id = await store.punishments.add(
        CHAT, USER, "ban", source="manual", moderator_id=7, until=None, now=NOW
    )
    kick_id = await store.punishments.add(CHAT, USER, "kick", source="manual", now=NOW)
    assert mute_id != ban_id != kick_id

    record = await store.punishments.get(ban_id)
    assert record is not None
    assert record.kind == "ban"
    assert record.source == "manual"
    assert record.moderator_id == 7
    assert record.until is None

    active = await store.punishments.list_active(CHAT, USER, now=NOW)
    assert {row.kind for row in active} == {"mute", "ban"}

    # The mute expires on its own; the permanent ban does not.
    after = await store.punishments.list_active(CHAT, USER, now=NOW + 3601)
    assert [row.kind for row in after] == ["ban"]

    assert len(await store.punishments.list_for_user(CHAT, USER, limit=10)) == 3
    assert await store.punishments.revoke(ban_id, now=NOW) is True
    assert await store.punishments.revoke(ban_id, now=NOW) is False
    # Revoking the ban leaves the running mute alone.
    assert [row.kind for row in await store.punishments.list_active(CHAT, USER, now=NOW)] == [
        "mute"
    ]
    assert await store.punishments.revoke_active(CHAT, USER, ("mute", "ban"), now=NOW) == 1
    assert await store.punishments.list_active(CHAT, USER, now=NOW) == []
    assert await store.punishments.revoke_active(CHAT, USER, ("mute",), now=NOW) == 0


async def check_punishment_event_link(store: Any) -> None:
    event_id = await store.events.add(CHAT, verdict="block", now=NOW)
    punishment_id = await store.punishments.add(
        CHAT, USER, "ban", source="auto", event_id=event_id, now=NOW
    )
    record = await store.punishments.get(punishment_id)
    assert record.event_id == event_id


async def check_immunities(store: Any) -> None:
    await store.immunities.grant(CHAT, USER, until=NOW + 600, granted_by=1, now=NOW)
    assert await store.immunities.is_active(CHAT, USER, now=NOW) is True
    assert await store.immunities.until(CHAT, USER, now=NOW) == NOW + 600
    assert await store.immunities.is_active(CHAT, USER, now=NOW + 601) is False
    assert await store.immunities.until(CHAT, USER, now=NOW + 601) is None

    # Re-granting extends the same row instead of adding another.
    await store.immunities.grant(CHAT, USER, until=NOW + 1200, now=NOW + 10)
    assert await store.immunities.until(CHAT, USER, now=NOW + 700) == NOW + 1200

    assert await store.immunities.revoke(CHAT, USER) is True
    assert await store.immunities.revoke(CHAT, USER) is False
    assert await store.immunities.purge_expired(now=NOW + 5000) == 0


async def check_portal_core(portal: Any) -> None:
    await portal.register_account(USER, "user@example.com", "Secret123", now=NOW)
    assert await portal.authenticate(USER, "Secret123") == USER
    assert await portal.authenticate("user@example.com", "Secret123") == USER
    assert await portal.get_account_email(USER) == "user@example.com"
    org = await portal.create_org(USER, name="Org A", now=NOW)
    assert org["name"] == "Org A"
    assert [row["id"] for row in await portal.list_orgs(USER)] == [org["id"]]

    token = await portal.create_session(USER, active_org_id=org["id"], now=NOW)
    resolved = await portal.resolve_session(token, now=NOW)
    assert resolved is not None
    assert resolved["telegram_id"] == USER
    assert resolved["active_org_id"] == org["id"]
    assert await portal.resolve_session(token, now=NOW + 10**9) is None

    await portal.destroy_session(token)
    assert await portal.resolve_session(token, now=NOW) is None


async def check_analytics_scope(store: Any, analytics: Any, portal: Any) -> None:
    """Изоляция организаций и гостевой обзор — одинаково на обоих бэкендах.

    ``org_id=<id>`` — только строки этой организации; ``org_id=None`` —
    глобальный обзор (гость демо-витрины), а не «пусто»; ``org_id=0`` — пусто
    (сессия без выбранной организации). Раньше проверялось лишь «гость видит
    пусто» на пустой БД, то есть изоляция фактически не тестировалась.
    """
    await store.chats.get_or_create(CHAT, title="Org A chat", now=NOW)
    await store.chats.get_or_create(CHAT + 1, title="Org B chat", now=NOW)
    await portal.register_account(USER, "user@example.com", "Secret123", now=NOW)
    await portal.register_account(OTHER, "other@example.com", "Secret123", now=NOW)
    org_a = await portal.create_org(USER, name="Org A", now=NOW)
    org_b = await portal.create_org(OTHER, name="Org B", now=NOW)
    assert await portal.link_chat(CHAT, USER, now=NOW) == org_a["id"]
    assert await portal.link_chat(CHAT + 1, OTHER, now=NOW) == org_b["id"]

    def ids(payload: dict[str, Any]) -> list[int]:
        return [row["chat_id"] for row in payload["items"]]

    assert ids(await analytics.list_chats(org_id=org_a["id"], limit=10)) == [CHAT]
    assert ids(await analytics.list_chats(org_id=org_b["id"], limit=10)) == [CHAT + 1]
    assert ids(await analytics.list_chats(org_id=0, limit=10)) == []

    guest = await analytics.list_chats(org_id=None, limit=10)
    assert sorted(ids(guest)) == sorted([CHAT, CHAT + 1])
    assert guest["total"] == 2


CHECKS: list[tuple[str, Callable[..., Awaitable[None]]]] = [
    ("ping", check_ping),
    ("chat_get_or_create", check_chat_get_or_create),
    ("chat_update", check_chat_update),
    ("chat_list_enabled", check_chat_list_enabled),
    ("filters_roundtrip", check_filters_roundtrip),
    ("whitelist", check_whitelist),
    ("warnings_lifecycle", check_warnings_lifecycle),
    ("events", check_events),
    ("settings", check_settings),
    ("pending_deletes", check_pending_deletes),
    ("seen_users", check_seen_users),
    ("punishments", check_punishments),
    ("punishment_event_link", check_punishment_event_link),
    ("immunities", check_immunities),
]

PORTAL_CHECKS: list[tuple[str, Callable[..., Awaitable[None]]]] = [
    ("portal_core", check_portal_core),
]

ANALYTICS_CHECKS: list[tuple[str, Callable[..., Awaitable[None]]]] = [
    ("analytics_scope", check_analytics_scope),
]

__all__ = ["ANALYTICS_CHECKS", "CHECKS", "PORTAL_CHECKS"]
