"""Домен портала: аккаунты, организации, роли, коды и сессии.

Тесты работают напрямую с ``app.services.portal`` на временной БД: тот же
код используют бот (ЛС) и HTTP-API сайта, поэтому проверяем правила здесь.
"""

from __future__ import annotations

import pytest

from app.db.repositories import Repositories
from app.services import portal

OWNER = 101
MEMBER = 202
OWNER_EMAIL = "owner@example.com"
MEMBER_EMAIL = "member@example.com"


async def test_password_hash_and_strength() -> None:
    stored = portal.hash_password("secret123")
    assert stored.startswith("$argon2id$")
    assert portal.verify_password("secret123", stored)
    assert not portal.verify_password("secret124", stored)
    assert not portal.verify_password("secret123", "broken")

    # "12345678" — не «короткий», а из списка утечек: ловит auth.password_strength.
    for weak in ("short1", "12345678", "password"):
        with pytest.raises(portal.PortalError) as error:
            portal.check_password_strength(weak)
        assert error.value.code == "weak_password"
    portal.check_password_strength("letters1")


async def test_register_login_and_duplicates(db) -> None:
    await portal.register_account(db, OWNER, OWNER_EMAIL, "secret123")
    assert await portal.authenticate(db, OWNER, "secret123") == OWNER
    # Вход по email (регистр и пробелы нормализуются).
    assert await portal.authenticate(db, "  Owner@Example.COM ", "secret123") == OWNER
    assert await portal.authenticate(db, str(OWNER), "secret123") == OWNER

    with pytest.raises(portal.PortalError) as error:
        await portal.register_account(db, OWNER, "other@example.com", "secret123")
    assert error.value.code == "account_exists"

    # Тот же email в другом регистре — тоже дубликат.
    with pytest.raises(portal.PortalError) as error:
        await portal.register_account(db, MEMBER, " OWNER@example.com ", "secret123")
    assert error.value.code == "email_exists"

    with pytest.raises(portal.PortalError) as error:
        await portal.register_account(db, MEMBER, "not-an-email", "secret123")
    assert error.value.code == "bad_email"

    with pytest.raises(portal.PortalError) as error:
        await portal.authenticate(db, OWNER, "wrong123")
    assert error.value.code == "bad_credentials"

    with pytest.raises(portal.PortalError) as error:
        await portal.authenticate(db, "nobody@example.com", "secret123")
    assert error.value.code == "bad_credentials"

    with pytest.raises(portal.PortalError) as error:
        await portal.authenticate(db, "not-an-identifier", "secret123")
    assert error.value.code == "bad_credentials"

    with pytest.raises(portal.PortalError) as error:
        await portal.register_account(db, 0, OWNER_EMAIL, "secret123")
    assert error.value.code == "bad_telegram_id"

    assert await portal.get_account_email(db, OWNER) == OWNER_EMAIL


async def test_normalize_email_rejects_garbage() -> None:
    assert portal.normalize_email(" User@Example.COM ") == "user@example.com"
    for bad in ("", "user", "user@", "@example.com", "user@localhost", "a b@example.com",
                "user@example..com", "x" * 65 + "@example.com"):
        with pytest.raises(portal.PortalError) as error:
            portal.normalize_email(bad)
        assert error.value.code == "bad_email"


async def test_legacy_account_without_email_logs_in_by_id(db) -> None:
    await db.execute(
        "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) VALUES (?, ?, ?)",
        (OWNER, portal.hash_password("secret123"), 1),
    )
    await db.commit()
    assert await portal.get_account_email(db, OWNER) is None
    assert await portal.authenticate(db, OWNER, "secret123") == OWNER


async def test_login_identifier_picks_single_value() -> None:
    assert portal.login_identifier(" 123 ") == "123"
    assert portal.login_identifier(None, 123) == 123
    assert portal.login_identifier(None, None, " User@Example.com ") == "User@Example.com"
    assert (
        portal.login_identifier("user@example.com", 123, "other@example.com") == "user@example.com"
    )
    with pytest.raises(portal.PortalError) as error:
        portal.login_identifier("  ", None, "")
    assert error.value.code == "bad_login"


async def test_create_org_adds_owner_and_limits(db) -> None:
    first = await portal.create_org(db, OWNER)
    assert first["name"] == "Организация 1"
    assert await portal.get_membership(db, first["id"], OWNER) == "owner"

    for _ in range(portal.MAX_ORGS_PER_OWNER - 1):
        await portal.create_org(db, OWNER)
    with pytest.raises(portal.PortalError) as error:
        await portal.create_org(db, OWNER)
    assert error.value.code == "org_limit"

    listed = await portal.list_orgs(db, OWNER)
    assert len(listed) == portal.MAX_ORGS_PER_OWNER
    assert all(org["is_owner"] for org in listed)
    assert await portal.list_orgs(db, MEMBER) == []


async def test_chat_links_to_owner_org_created_later(db) -> None:
    """Бот добавили раньше организации: чат привяжется при создании."""
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(-1001)
    assert await portal.link_chat(db, -1001, OWNER) is None
    org = await portal.create_org(db, OWNER)
    row = await (await db.execute("SELECT org_id FROM chats WHERE chat_id = -1001")).fetchone()
    assert row["org_id"] == org["id"]
    assert (await portal.list_orgs(db, OWNER))[0]["chats_total"] == 1

    # Второй чат привязывается сразу к уже существующей организации.
    await repos.chats.get_or_create(-1002)
    assert await portal.link_chat(db, -1002, OWNER) == org["id"]


async def test_chat_links_to_newest_org(db) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(-1001)
    await portal.create_org(db, OWNER)
    newest = await portal.create_org(db, OWNER)
    assert await portal.link_chat(db, -1001, OWNER) == newest["id"]


async def test_connect_code_is_one_time_and_owner_only(db) -> None:
    org = await portal.create_org(db, OWNER)
    await portal.register_account(db, MEMBER, "member@example.com", "secret123")

    with pytest.raises(portal.PortalError):
        await portal.create_connect_code(db, org["id"], MEMBER)

    issued = await portal.create_connect_code(db, org["id"], OWNER, now=1000)
    assert issued["expires_at"] == 1000 + portal.CONNECT_CODE_TTL

    with pytest.raises(portal.PortalError) as error:
        await portal.redeem_code(db, issued["code"], MEMBER, now=1100)
    assert error.value.code == "code_invalid"  # код выдан другому

    result = await portal.redeem_code(db, issued["code"], OWNER, now=1200)
    assert result["org"]["id"] == org["id"]
    assert result["role_key"] == "owner"

    with pytest.raises(portal.PortalError) as error:
        await portal.redeem_code(db, issued["code"], OWNER, now=1300)
    assert error.value.code == "code_used"


async def test_code_expires_after_five_minutes(db) -> None:
    org = await portal.create_org(db, OWNER)
    issued = await portal.create_connect_code(db, org["id"], OWNER, now=1000)
    with pytest.raises(portal.PortalError) as error:
        await portal.redeem_code(db, issued["code"], OWNER, now=1000 + portal.CONNECT_CODE_TTL)
    assert error.value.code == "code_expired"


async def test_invite_code_grants_role_permissions(db) -> None:
    org = await portal.create_org(db, OWNER)
    await portal.register_account(db, MEMBER, "member@example.com", "secret123")

    issued = await portal.create_invite_code(db, org["id"], OWNER, "viewer")
    result = await portal.redeem_code(db, issued["code"], MEMBER)
    assert result["role_key"] == "viewer"
    assert await portal.get_membership(db, org["id"], MEMBER) == "viewer"

    perms = await portal.member_permissions(db, org["id"], MEMBER)
    assert perms == list(portal.PRESETS["viewer"]["perms"])
    with pytest.raises(portal.PortalError) as error:
        await portal.ensure_permission(db, org["id"], MEMBER, portal.PERM_SETTINGS)
    assert error.value.code == "forbidden"

    with pytest.raises(portal.PortalError) as error:
        await portal.create_invite_code(db, org["id"], OWNER, "missing")
    assert error.value.code == "role_missing"


async def test_custom_role_lifecycle(db) -> None:
    org = await portal.create_org(db, OWNER)
    role = await portal.create_role(
        db,
        org["id"],
        OWNER,
        key="Auditor",
        name="Аудитор",
        perms=[portal.PERM_DASHBOARD, "unknown"],
    )
    assert role["key"] == "auditor"
    assert role["perms"] == [portal.PERM_DASHBOARD]

    with pytest.raises(portal.PortalError) as error:
        await portal.create_role(db, org["id"], OWNER, "auditor", "", ["dashboard"])
    assert error.value.code == "role_exists"

    with pytest.raises(portal.PortalError):
        await portal.create_role(db, org["id"], OWNER, "owner", "", ["dashboard"])

    roles = await portal.list_roles(db, org["id"])
    keys = {item["key"] for item in roles}
    assert {"owner", "admin", "analyst", "viewer", "auditor"} <= keys
    assert await portal.role_permissions(db, org["id"], "auditor") == [portal.PERM_DASHBOARD]


async def test_sessions_expire_and_switch_org(db) -> None:
    org = await portal.create_org(db, OWNER)
    token = await portal.create_session(db, OWNER, now=1000)
    session = await portal.resolve_session(db, token, now=1100)
    assert session is not None and session["telegram_id"] == OWNER

    with pytest.raises(portal.PortalError):
        await portal.select_org(db, token, org["id"] + 999, OWNER)

    await portal.select_org(db, token, org["id"], OWNER)
    session = await portal.resolve_session(db, token, now=1200)
    assert session["active_org_id"] == org["id"]

    await portal.destroy_session(db, token)
    assert await portal.resolve_session(db, token, now=1300) is None

    expiring = await portal.create_session(db, OWNER, now=2000)
    assert await portal.resolve_session(db, expiring, now=2000 + portal.SESSION_TTL) is None
    assert await portal.resolve_session(db, "", now=2000) is None


async def test_resolve_session_works_on_read_only_connection(db) -> None:
    """Чтение сессии не должно писать в БД: API открывает ``query_only``."""
    token = await portal.create_session(db, OWNER, now=1000)
    await db.execute("PRAGMA query_only=ON")
    try:
        assert await portal.resolve_session(db, token, now=1000 + portal.SESSION_TTL) is None
        assert (await portal.resolve_session(db, token, now=1100))["telegram_id"] == OWNER
    finally:
        await db.execute("PRAGMA query_only=OFF")

    # Просроченная сессия осталась в таблице: чистит отдельный вызов.
    async with db.execute("SELECT COUNT(*) AS n FROM portal_sessions") as cur:
        assert int((await cur.fetchone())["n"]) == 1
    assert await portal.purge_expired_sessions(db, now=1000 + portal.SESSION_TTL) == 1


async def test_insert_code_retries_on_collision(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """Короткий код мог совпасть с уже существующим: повторяем, а не падаем."""
    org = await portal.create_org(db, OWNER)
    other = await portal.create_org(db, MEMBER)
    # Занимаем код, который генератор выдаст первым: вставка упрётся в PRIMARY KEY.
    await db.execute(
        "INSERT INTO portal_codes(code, org_id, kind, role_key, telegram_id, "
        "created_at, expires_at) VALUES ('AABBCCDD', ?, 'connect', 'owner', ?, 1, 999999)",
        (other["id"], MEMBER),
    )
    await db.commit()

    original = portal._new_code
    codes = iter(["AABBCCDD", "EEFF0011"])
    monkeypatch.setattr(portal, "_new_code", lambda: next(codes))
    try:
        issued = await portal.create_connect_code(db, org["id"], OWNER, now=1000)
    finally:
        monkeypatch.setattr(portal, "_new_code", original)
    assert issued["code"] == "EEFF0011"


async def test_members_feed_reflects_invites(db) -> None:
    org = await portal.create_org(db, OWNER)
    await portal.register_account(db, MEMBER, "member@example.com", "secret123")
    code = await portal.create_invite_code(db, org["id"], OWNER, "analyst")
    await portal.redeem_code(db, code["code"], MEMBER)

    members = await portal.members(db, org["id"])
    assert {int(item["telegram_id"]) for item in members} == {OWNER, MEMBER}
    assert {item["role_key"] for item in members} == {"owner", "analyst"}


async def test_rename_org_owner_and_settings_permission(db) -> None:
    org = await portal.create_org(db, OWNER, "Старое имя")
    renamed = await portal.rename_org(db, org["id"], OWNER, "  Новое имя  ")
    assert renamed["name"] == "Новое имя"
    assert (await portal.get_org(db, org["id"]))["name"] == "Новое имя"

    # Право settings есть у admin-пресета: переименование разрешено.
    await portal.register_account(db, MEMBER, "member@example.com", "secret123")
    code = await portal.create_invite_code(db, org["id"], OWNER, "admin")
    await portal.redeem_code(db, code["code"], MEMBER)
    await portal.rename_org(db, org["id"], MEMBER, "Имя от админа")
    assert (await portal.get_org(db, org["id"]))["name"] == "Имя от админа"


async def test_rename_org_rejects_foreign_tenant_and_empty_name(db) -> None:
    org = await portal.create_org(db, OWNER, "Своя")
    foreign = await portal.create_org(db, MEMBER, "Чужая")

    with pytest.raises(portal.PortalError) as error:
        await portal.rename_org(db, org["id"], MEMBER, "Взлом")
    assert error.value.code == "forbidden"
    assert (await portal.get_org(db, org["id"]))["name"] == "Своя"

    with pytest.raises(portal.PortalError) as error:
        await portal.rename_org(db, foreign["id"], MEMBER, "   ")
    assert error.value.code == "bad_name"

    with pytest.raises(portal.PortalError) as error:
        await portal.rename_org(db, foreign["id"], MEMBER, "x" * (portal.MAX_ORG_NAME + 1))
    assert error.value.code == "bad_name"


async def test_profile_comes_from_telegram_parts(db) -> None:
    saved = await portal.touch_profile(
        db, OWNER, first_name=" Ирина ", last_name="Соколова"
    )
    assert saved["display_name"] == "Ирина Соколова"

    profile = await portal.get_profile(db, OWNER)
    assert profile is not None
    assert profile["first_name"] == "Ирина"
    assert profile["last_name"] == "Соколова"
    assert profile["display_name"] == "Ирина Соколова"

    # Повторное касание обновляет имя, а не дублирует строку.
    await portal.touch_profile(db, OWNER, first_name="Ирина", last_name="Петрова")
    assert (await portal.get_profile(db, OWNER))["display_name"] == "Ирина Петрова"

    with pytest.raises(portal.PortalError) as error:
        await portal.touch_profile(db, OWNER, first_name=" ", last_name="")
    assert error.value.code == "bad_name"


async def test_profile_falls_back_to_seen_users(db) -> None:
    repos = Repositories.from_connection(db)
    await repos.seen_users.touch(1, OWNER, username="irina", full_name="Ирина Соколова")
    profile = await portal.get_profile(db, OWNER)
    assert profile is not None
    assert profile["display_name"] == "Ирина Соколова"
    assert await portal.get_profile(db, 999) is None
