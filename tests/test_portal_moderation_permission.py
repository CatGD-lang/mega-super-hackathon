"""Право ``moderate``: исполнение действий через сайт — отдельно от карантина.

Карточка SYNC-PERMS: у панели появляется собственное явное право
``portal.PERM_MODERATE = 'moderate'`` для write-действий сайта (удаление,
предупреждение, бан). Оно НЕ является ``PERM_QUARANTINE``: карантин остаётся
только чтением очереди ручной проверки. Право входит в пресеты owner/admin и
не выдаётся по умолчанию произвольным кастомным ролям — только если владелец
явно перечислил ``moderate`` в ``perms``.

SQLite-права вычисляются в ``app/services/portal.py`` (``PRESETS`` для
пресетов, ``portal_roles.perms`` для кастомных ролей); PG-бэкенд импортирует
те же ``PRESETS``/``ALL_PERMS`` из этого модуля, поэтому отдельные PG-правки
(включая DDL) не нужны — паритет проверяется статически ниже.
"""

from __future__ import annotations

import json

import pytest

from app.services import portal

OWNER = 501
MEMBER = 502
OTHER_MEMBER = 503
ADMIN_MEMBER = 504


async def _seed_org(db) -> int:
    """Организация с владельцем; аккаунты не нужны — код погашается без пароля."""
    org = await portal.create_org(db, OWNER)
    return int(org["id"])


async def _add_member(db, org_id: int, telegram_id: int, role_key: str) -> None:
    """Добавить участника с ролью обычным инвайт-кодом (без ручных INSERT)."""
    issued = await portal.create_invite_code(db, org_id, OWNER, role_key)
    await portal.redeem_code(db, issued["code"], telegram_id)


async def test_moderate_is_own_permission_not_quarantine() -> None:
    assert portal.PERM_MODERATE == "moderate"
    assert portal.PERM_QUARANTINE == "quarantine"
    assert portal.PERM_MODERATE in portal.ALL_PERMS
    assert portal.PERM_QUARANTINE in portal.ALL_PERMS
    # Карантин и исполнение действий — разные права, не псевдонимы.
    assert portal.PERM_MODERATE != portal.PERM_QUARANTINE


def test_presets_grant_moderate_only_to_owner_and_admin() -> None:
    assert portal.PERM_MODERATE in portal.PRESETS["owner"]["perms"]
    assert portal.PERM_MODERATE in portal.PRESETS["admin"]["perms"]
    assert portal.PERM_MODERATE not in portal.PRESETS["analyst"]["perms"]
    assert portal.PERM_MODERATE not in portal.PRESETS["viewer"]["perms"]
    # Набор прав наблюдателя не разъехался с прежним поведением.
    assert portal.PRESETS["viewer"]["perms"] == (
        portal.PERM_DASHBOARD,
        portal.PERM_JOURNAL,
        portal.PERM_CHATS,
    )


async def test_owner_can_execute(db) -> None:
    org_id = await _seed_org(db)
    await portal.ensure_moderate_permission(db, org_id, OWNER)
    assert portal.PERM_MODERATE in await portal.member_permissions(db, org_id, OWNER)


async def test_admin_can_execute(db) -> None:
    org_id = await _seed_org(db)
    assert await portal.role_permissions(db, org_id, "admin") == list(
        portal.PRESETS["admin"]["perms"]
    )
    await _add_member(db, org_id, ADMIN_MEMBER, "admin")
    await portal.ensure_moderate_permission(db, org_id, ADMIN_MEMBER)


async def test_quarantine_only_custom_role_cannot_execute(db) -> None:
    org_id = await _seed_org(db)
    # Кастомная роль «только карантин»: чтение очереди без права действий.
    await portal.create_role(
        db,
        org_id,
        OWNER,
        "watcher",
        "Наблюдатель карантина",
        [portal.PERM_DASHBOARD, portal.PERM_QUARANTINE],
    )
    await _add_member(db, org_id, MEMBER, "watcher")

    perms = await portal.member_permissions(db, org_id, MEMBER)
    assert portal.PERM_QUARANTINE in perms
    assert portal.PERM_MODERATE not in perms

    # Чтение карантина разрешено, исполнение действий — нет.
    await portal.ensure_permission(db, org_id, MEMBER, portal.PERM_QUARANTINE)
    with pytest.raises(portal.PortalError) as error:
        await portal.ensure_moderate_permission(db, org_id, MEMBER)
    assert error.value.code == "forbidden"


async def test_viewer_cannot_execute_and_cannot_read_quarantine(db) -> None:
    org_id = await _seed_org(db)
    await _add_member(db, org_id, OTHER_MEMBER, "viewer")

    perms = await portal.member_permissions(db, org_id, OTHER_MEMBER)
    assert portal.PERM_MODERATE not in perms
    assert portal.PERM_QUARANTINE not in perms

    with pytest.raises(portal.PortalError) as moderate:
        await portal.ensure_moderate_permission(db, org_id, OTHER_MEMBER)
    assert moderate.value.code == "forbidden"
    with pytest.raises(portal.PortalError):
        await portal.ensure_permission(db, org_id, OTHER_MEMBER, portal.PERM_QUARANTINE)


async def test_moderate_is_explicit_opt_in_for_custom_role(db) -> None:
    org_id = await _seed_org(db)
    created = await portal.create_role(
        db,
        org_id,
        OWNER,
        "moderator",
        "Модератор",
        [portal.PERM_DASHBOARD, portal.PERM_MODERATE, "bogus"],
    )
    assert created["perms"] == [portal.PERM_DASHBOARD, portal.PERM_MODERATE]

    await _add_member(db, org_id, MEMBER, "moderator")
    await portal.ensure_moderate_permission(db, org_id, MEMBER)


async def test_legacy_custom_role_gets_no_moderate_implicitly(db) -> None:
    """Роль, сохранённая до появления права, не получает ``moderate`` сама."""
    org_id = await _seed_org(db)
    await db.execute(
        "INSERT INTO portal_roles(org_id, key, name, perms, created_at) VALUES (?, ?, ?, ?, ?)",
        (
            org_id,
            "legacy",
            "Старая роль",
            json.dumps([portal.PERM_DASHBOARD, portal.PERM_QUARANTINE]),
            1000,
        ),
    )
    await db.commit()
    await _add_member(db, org_id, OTHER_MEMBER, "legacy")

    assert await portal.role_permissions(db, org_id, "legacy") == [
        portal.PERM_DASHBOARD,
        portal.PERM_QUARANTINE,
    ]
    with pytest.raises(portal.PortalError):
        await portal.ensure_moderate_permission(db, org_id, OTHER_MEMBER)


def test_pg_portal_reuses_same_presets_and_permission_list() -> None:
    """PG-бэкенд берёт ``PRESETS``/``ALL_PERMS`` отсюда — паритет без PG-правок."""
    pg_portal = pytest.importorskip("app.db.pg.portal", reason="PG-бэкенд требует asyncpg")
    assert pg_portal.PRESETS is portal.PRESETS
    assert tuple(pg_portal.ALL_PERMS) == portal.ALL_PERMS
    assert portal.PERM_MODERATE in pg_portal.PRESETS["owner"]["perms"]
    assert portal.PERM_MODERATE in pg_portal.PRESETS["admin"]["perms"]
