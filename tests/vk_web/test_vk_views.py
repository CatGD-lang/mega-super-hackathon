"""SQLite panel projections over overlapping Telegram and VK identities."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from app.services.feed_policy import RETENTION_SECONDS
from web import db_api
from web.moderation_view import events_view, rules_view

TG = -10012345
VK = -(2**52)
MOVED = VK - 1
FOREIGN = VK - 2
DM = VK - 3
UNLINKED = VK - 4
NOW = 1_800_000_000
LARGE = 2**53 + 7


@pytest.fixture
async def mixed(db):
    await db.executemany(
        """INSERT INTO chats(chat_id, title, created_at, updated_at, org_id, platform,
           bot_id, native_peer_id, peer_kind, added_by) VALUES (?, ?, 1, 1, ?, ?, ?, ?, ?, ?)""",
        [
            (TG, "TG title", 1, "telegram", None, None, None, 17),
            (VK, "VK title", 1, "vk", 7, 2_000_000_001, "conversation", LARGE),
            (MOVED, "moved", 1, "vk", 7, 2_000_000_002, "conversation", 17),
            (FOREIGN, "foreign", 2, "vk", 8, 2_000_000_001, "conversation", 17),
            (DM, "DM", 1, "vk", 9, 17, "dm", 17),
            (UNLINKED, "unlinked", None, "vk", 7, 2_000_000_003, "conversation", 17),
        ],
    )
    for event_id, chat_id, org_id, bot_id, rule in (
        (1, TG, None, None, "tg"),
        (2, VK, 1, 7, "vk"),
        (3, MOVED, 2, 7, "old_org"),
        (4, MOVED, None, 7, "before_link"),
        (5, FOREIGN, 2, 8, "foreign"),
        (6, DM, 1, 9, "dm"),
        (7, UNLINKED, None, 7, "unlinked"),
        (LARGE, VK, 1, 7, "vk_second"),
    ):
        platform = "telegram" if chat_id == TG else "vk"
        await db.execute(
            """INSERT INTO events(id, platform, chat_id, org_id, bot_id, message_id, user_id,
               verdict, action, rule_id, findings_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 17, 'review', 'review', ?, ?, ?)""",
            (event_id, platform, chat_id, org_id, bot_id, 9 if event_id != LARGE else 10, rule,
             json.dumps([{"rule_id": rule, "category": "SPAM"}]), NOW),
        )
        await db.execute(
            "INSERT INTO incident_texts(platform, event_id, chat_id, text, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (platform, event_id, chat_id, f"text:{rule}", NOW),
        )
    await db.executemany(
        """INSERT INTO seen_users(platform, chat_id, user_id, full_name, first_seen, last_seen)
           VALUES (?, ?, ?, ?, 1, 1)""",
        [("telegram", TG, 17, "TG user"), ("vk", VK, 17, "VK user"),
         ("vk", VK, LARGE, "VK wide ID"), ("vk", DM, 17, "hidden DM")],
    )
    await db.execute(
        "INSERT INTO staff(platform, chat_id, user_id, role, created_at) "
        "VALUES ('vk', ?, 17, 'auditor', 1)", (VK,),
    )
    await db.execute(
        "INSERT INTO chat_roles(chat_id, user_id, status, is_admin, checked_at) "
        "VALUES (?, 17, 'administrator', 1, 1)", (TG,),
    )
    for chat_id, snapshot in ((VK, 1), (VK, 2), (VK, None), (DM, 1)):
        await db.execute(
            "INSERT INTO warnings(platform, chat_id, user_id, org_id, created_at) "
            "VALUES ('vk', ?, 17, ?, ?)", (chat_id, snapshot, NOW),
        )
        await db.execute(
            """INSERT INTO punishments(platform, chat_id, org_id, user_id, kind, source,
               effect, moderator_id, created_at, reason) VALUES ('vk', ?, ?, 17, 'mute', 'manual',
               'emulated', ?, ?, 'private moderation note')""", (chat_id, snapshot, LARGE, NOW),
        )
    await db.execute(
        "INSERT INTO punishments(chat_id, user_id, kind, source, created_at, reason) "
        "VALUES (?, 17, 'ban', 'auto', ?, 'legacy reason')", (TG, NOW),
    )
    await db.execute(
        "INSERT INTO chat_filters(platform, chat_id, detector) VALUES ('vk', ?, 'keywords')",
        (VK,),
    )
    await db.execute(
        "INSERT INTO chat_rules(platform, chat_id, text, updated_by, updated_at) "
        "VALUES ('vk', ?, 'VK rules', ?, 1)", (VK, LARGE),
    )
    await db.execute(
        "INSERT INTO vk_poll_cursor(group_id, gap_reason, gap_from_ts) VALUES "
        "(7, NULL, NULL), (8, 'history_expired', 'private cursor'), (9, 'server_reset', 'DM')",
    )
    return db


async def test_chat_lists_details_and_tg_default(mixed):
    items = await db_api.list_chats(mixed, org_id=1)
    assert [c["chat_id"] for c in items] == [MOVED, VK, TG]
    assert [c["platform_label"] for c in items] == ["VK", "VK", "Telegram"]
    assert items[0]["events_total"] == items[0]["quarantine_open"] == 0
    assert items[1]["events_total"] == items[1]["quarantine_open"] == 2
    assert items[1]["warnings_active"] == items[1]["punishments_active"] == 1
    assert (await db_api.list_chats(mixed))[0]["chat_id"] == TG
    assert await db_api.list_chats(mixed, org_id=0) == []

    detail = await db_api.get_chat(mixed, VK, org_id=1)
    assert detail["chat_id"] == VK and detail["native_peer_id"] == 2_000_000_001
    assert detail["added_by"] == str(LARGE)
    assert detail["rules"]["updated_by"] == str(LARGE)
    assert detail["filters"][0]["detector"] == "keywords"
    for resource in (DM, FOREIGN, UNLINKED, detail["native_peer_id"]):
        assert await db_api.get_chat(mixed, resource, org_id=1) is None
    assert await db_api.get_chat(mixed, VK) is None


async def test_event_rules_graph_and_dashboard_exclude_old_snapshots(mixed):
    data = events_view(await db_api.list_events(mixed, org_id=1, limit=1))
    item = data["items"][0]
    assert data["total"] == 3 and item["id"] == str(LARGE)
    assert item["text"] == "text:vk_second" and item["full_name"] == "VK user"
    assert item["rule_title"] and item["action_label"]
    remaining = await db_api.list_events(mixed, org_id=1, after=data["next_cursor"], offset=99)
    assert [i["rule_id"] for i in remaining["items"]] == ["vk", "tg"]
    assert remaining["items"][-1]["user_id"] == 17
    assert remaining["items"][-1]["full_name"] == "TG user"
    assert (await db_api.list_events(mixed, org_id=1, chat_id=MOVED))["total"] == 0
    assert (await db_api.list_events(mixed, org_id=2, chat_id=MOVED))["total"] == 0
    assert (await db_api.list_events(mixed, org_id=1, verdict="block"))["total"] == 0
    assert (await db_api.list_events(mixed, org_id=1, rule_id="vk"))["total"] == 1
    assert (await db_api.list_events(mixed))["total"] == 1

    rules = rules_view(await db_api.list_rules(mixed, org_id=1, chat_id=VK))
    assert rules["filters"][0]["detector"] == "keywords"
    assert {row["rule_id"] for row in rules["top_rules"]} == {"tg", "vk", "vk_second"}
    assert (await db_api.list_rules(mixed, org_id=1, chat_id=FOREIGN))["filters"] == []
    graph = await db_api.link_graph(mixed, org_id=1, chat_id=VK)
    assert {edge["source"] for edge in graph["edges"]} == {"rule:vk", "rule:vk_second"}
    assert (await db_api.link_graph(mixed, org_id=1, chat_id=MOVED))["sample_size"] == 0

    view = await db_api.dashboard_stats(mixed, org_id=1, now=NOW)
    assert view["kpis"]["events_total"] == view["daily"][-1]["reviews"] == 3
    assert view["categories"][0]["count"] == 3
    assert view["kpis"]["warnings_active"] == 1 and view["kpis"]["punishments_active"] == 2
    assert view["vk_ingress_gap"] is False
    assert (await db_api.dashboard_stats(mixed, org_id=2, now=NOW))["vk_ingress_gap"] is True
    await mixed.execute("UPDATE vk_poll_cursor SET gap_reason = 'server_reset' WHERE group_id = 7")
    assert (await db_api.dashboard_stats(mixed, org_id=1, now=NOW))["vk_ingress_gap"] is True
    assert (await db_api.dashboard_stats(mixed, org_id=0, now=NOW))["daily"][-1]["total"] == 0


async def test_seen_users_and_punishments_preserve_source_and_precise_ids(mixed):
    first = await db_api.list_users(mixed, org_id=1, chat_id=VK, limit=1)
    item = first["items"][0]
    assert item["user_id"] == str(LARGE)
    assert item["profile_url"] == f"https://vk.com/id{LARGE}"
    second = await db_api.list_users(mixed, org_id=1, chat_id=VK, after=first["next_cursor"])
    vk_user = second["items"][0]
    assert vk_user["full_name"] == "VK user" and vk_user["staff_role"] == "auditor"
    assert vk_user["telegram_chat_status"] is None
    assert vk_user["warnings_active"] == vk_user["punishments_active"] == 1
    tg_user = (await db_api.list_users(mixed, org_id=1, chat_id=TG))["items"][0]
    assert tg_user["user_id"] == 17 and tg_user["telegram_chat_status"] == "administrator"
    assert "profile_url" not in tg_user and tg_user["staff_role"] is None
    assert (await db_api.list_users(mixed, org_id=1, chat_id=DM))["items"] == []

    first = await db_api.list_punishments(mixed, org_id=1, limit=1)
    assert first["items"][0]["source"] == "auto" and first["items"][0]["effect"] is None
    assert first["items"][0]["reason"] == "legacy reason"
    next_page = await db_api.list_punishments(mixed, org_id=1, after=first["next_cursor"])
    (vk_punishment,) = next_page["items"]
    assert vk_punishment["platform"] == "vk" and vk_punishment["source"] == "manual"
    assert vk_punishment["effect"] == "emulated" and vk_punishment["moderator_id"] == str(LARGE)
    assert vk_punishment["reason"] is None
    await mixed.execute("UPDATE chats SET org_id = 3 WHERE chat_id = ?", (VK,))
    for org in (1, 3):
        assert (await db_api.list_events(mixed, org_id=org, chat_id=VK))["items"] == []
        assert (await db_api.list_punishments(mixed, org_id=org, chat_id=VK))["items"] == []


@pytest.mark.parametrize("condition", ["ok", "denied", "expired", "unmarked", "disabled",
                                       "wrong_org", "wrong_chat", "wrong_cmid", "edit_only",
                                       "wrong_platform", "confirmed_deleted"])
async def test_quarantine_links_only_exact_current_original(mixed, condition):
    if condition != "unmarked":
        await mixed.execute(
            "INSERT INTO message_feed_groups(platform, chat_id) VALUES ('vk', ?)", (VK,),
        )
    if condition == "disabled":
        await mixed.execute("UPDATE chats SET enabled = 0 WHERE chat_id = ?", (VK,))
    if condition == "confirmed_deleted":
        await mixed.execute("UPDATE events SET auto_delete_confirmed_at = ? WHERE id = 2", (NOW,))
    if condition == "wrong_chat":
        await mixed.execute(
            "INSERT INTO message_feed_groups(platform, chat_id) VALUES ('vk', ?)", (MOVED,),
        )
    if condition == "edit_only":
        await mixed.execute(
            "INSERT INTO message_feed_edits(platform, chat_id, message_id, org_id, created_at, "
            "revision_key) VALUES ('vk', ?, 9, 1, ?, 'review-edit')", (VK, NOW),
        )
    elif condition == "wrong_platform":
        await mixed.execute(
            "INSERT INTO message_feed(platform, chat_id, message_id, org_id, created_at) "
            "VALUES ('telegram', ?, 9, 1, ?)", (TG, NOW),
        )
    else:
        await mixed.execute(
            "INSERT INTO message_feed(platform, chat_id, message_id, org_id, created_at, "
            "message_url) VALUES ('vk', ?, ?, ?, ?, 'https://untrusted.invalid/private')",
            (MOVED if condition == "wrong_chat" else VK, 11 if condition == "wrong_cmid" else 9,
             2 if condition == "wrong_org" else 1, NOW - RETENTION_SECONDS if condition == "expired"
             else NOW),
        )
    data = await db_api.list_quarantine(
        mixed, org_id=1, can_moderate=condition != "denied", now=NOW,
    )
    assert data["open"] == 3
    urls = {item["rule_id"]: item["feed_url"] for item in data["items"] if "feed_url" in item}
    if condition != "ok":
        assert not urls
    else:
        assert set(urls) == {"vk"}
        url = urlsplit(urls["vk"])
        assert url.path == "/messages.html" and not url.netloc and not url.scheme
        assert parse_qs(url.query) == {
            "org_id": ["1"], "chat_id": [str(VK)], "message_id": ["9"], "created_at": [str(NOW)],
        }


async def test_public_health_only_exposes_aggregate_and_schema(mixed):
    health = await db_api.get_health(mixed)
    assert set(health) == {"status", "generated_at", "tables", "platforms"}
    assert health["platforms"] == {"telegram": {"schema": True}, "vk": {"schema": True}}
    assert type(health["tables"]["events"]) is int
    assert "private cursor" not in json.dumps(health)
    assert "vk_poll_cursor" not in health["tables"]
