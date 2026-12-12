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
from tests.pg_support import PG_DSN, available

OWNER = 501
MEMBER = 502
OTHER_MEMBER = 503
ADMIN_MEMBER = 504
MANAGER = 505
DEPUTY = 506

#: Всё, что выдаётся в тестах, — «после включения» moderate, если не сказано иное.
AFTER_EPOCH = portal.MODERATE_INVITE_EPOCH + 1000


async def _seed_org(db) -> int:
    """Организация с владельцем; аккаунты не нужны — код погашается без пароля."""
    org = await portal.create_org(db, OWNER)
    return int(org["id"])


async def _add_member(
    db, org_id: int, telegram_id: int, role_key: str, *, now: int | None = None
) -> None:
    """Добавить участника с ролью обычным инвайт-кодом (без ручных INSERT)."""
    issued = await portal.create_invite_code(
        db, org_id, OWNER, role_key, now=AFTER_EPOCH if now is None else now
    )
    redeem_at = AFTER_EPOCH + 1 if now is None else now + 1
    await portal.redeem_code(db, issued["code"], telegram_id, now=redeem_at)


async def _grant_manager_role(db, org_id: int) -> None:
    """Роль без moderate, но с ``settings``/``codes`` — кандидат на эскалацию."""
    await portal.create_role(
        db,
        org_id,
        OWNER,
        "manager",
        "Менеджер",
        [portal.PERM_DASHBOARD, portal.PERM_SETTINGS, portal.PERM_CODES],
    )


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


# --- Эскалация: moderate выдаёт только тот, у кого оно есть -------------------


async def test_settings_without_moderate_cannot_create_moderate_role(db) -> None:
    """``PERM_SETTINGS`` больше не даёт создать роль с ``moderate``."""
    org_id = await _seed_org(db)
    await _grant_manager_role(db, org_id)
    await _add_member(db, org_id, MANAGER, "manager")

    with pytest.raises(portal.PortalError) as error:
        await portal.create_role(
            db,
            org_id,
            MANAGER,
            "sneaky",
            "Тихушник",
            [portal.PERM_DASHBOARD, portal.PERM_MODERATE],
        )
    assert error.value.code == "forbidden"

    # Роль без moderate менеджер по-прежнему создаёт.
    created = await portal.create_role(
        db, org_id, MANAGER, "helper", "Помощник", [portal.PERM_DASHBOARD]
    )
    assert created["perms"] == [portal.PERM_DASHBOARD]


async def test_codes_without_moderate_cannot_invite_to_moderate_roles(db) -> None:
    """``PERM_CODES`` без ``moderate`` не зовёт в admin/owner/роль с moderate."""
    org_id = await _seed_org(db)
    await _grant_manager_role(db, org_id)
    await _add_member(db, org_id, MANAGER, "manager")
    await portal.create_role(
        db,
        org_id,
        OWNER,
        "moder",
        "Модератор",
        [portal.PERM_DASHBOARD, portal.PERM_MODERATE],
    )

    for role_key in ("admin", "owner", "moder"):
        with pytest.raises(portal.PortalError) as error:
            await portal.create_invite_code(db, org_id, MANAGER, role_key, now=AFTER_EPOCH)
        assert error.value.code == "forbidden"

    # Роль без moderate менеджер приглашает как раньше.
    issued = await portal.create_invite_code(db, org_id, MANAGER, "viewer", now=AFTER_EPOCH)
    assert issued["role_key"] == "viewer"


async def test_owner_role_invite_requires_org_owner_even_with_moderate(db) -> None:
    """Скрытый invite-to-owner закрыт: owner-роль выдаёт только владелец."""
    org_id = await _seed_org(db)
    await portal.create_role(
        db,
        org_id,
        OWNER,
        "deputy",
        "Заместитель",
        [portal.PERM_DASHBOARD, portal.PERM_MODERATE, portal.PERM_CODES],
    )
    await _add_member(db, org_id, DEPUTY, "deputy")

    with pytest.raises(portal.PortalError) as error:
        await portal.create_invite_code(db, org_id, DEPUTY, "owner", now=AFTER_EPOCH)
    assert error.value.code == "forbidden"

    # Заместитель с moderate зовёт в admin (это его уровень), но не в owner.
    assert (await portal.create_invite_code(db, org_id, DEPUTY, "admin", now=AFTER_EPOCH))[
        "role_key"
    ] == "admin"
    # Сам владелец owner-инвайт выдаёт.
    assert (await portal.create_invite_code(db, org_id, OWNER, "owner", now=AFTER_EPOCH))[
        "role_key"
    ] == "owner"


async def test_stale_moderate_invite_is_not_silently_redeemed(db) -> None:
    """Старый invite на admin/owner не выдаёт новые права молча."""
    org_id = await _seed_org(db)
    stale_at = portal.MODERATE_INVITE_EPOCH - 10
    code = await portal.create_invite_code(db, org_id, OWNER, "admin", now=stale_at)

    with pytest.raises(portal.PortalError) as error:
        await portal.redeem_code(db, code["code"], MEMBER, now=AFTER_EPOCH)
    assert error.value.code == "code_reissue"
    # Код не сгорел: перевыпуск возможен, used_at остался пустым.
    async with db.execute(
        "SELECT used_at FROM portal_codes WHERE code = ?", (code["code"],)
    ) as cur:
        assert (await cur.fetchone())["used_at"] is None

    # Такой же старый инвайт на роль без moderate погашается как раньше.
    legacy = await portal.create_invite_code(db, org_id, OWNER, "viewer", now=stale_at)
    redeemed = await portal.redeem_code(db, legacy["code"], MEMBER, now=AFTER_EPOCH)
    assert redeemed["role_key"] == "viewer"

    # Новый инвайт на admin погашается и даёт moderate.
    fresh = await portal.create_invite_code(db, org_id, OWNER, "admin", now=AFTER_EPOCH)
    await portal.redeem_code(db, fresh["code"], OTHER_MEMBER, now=AFTER_EPOCH + 1)
    assert portal.PERM_MODERATE in await portal.member_permissions(db, org_id, OTHER_MEMBER)


@pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")
async def test_pg_guards_mirror_sqlite() -> None:
    """Те же антиэскалационные проверки в ``PgPortalStore`` (PG skipped без DSN)."""
    import asyncpg

    from app.db.pg.portal import PgPortalStore

    pool = await asyncpg.create_pool(PG_DSN, min_size=1, max_size=2)
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM portal_codes; DELETE FROM portal_roles; "
                "DELETE FROM portal_members; DELETE FROM portal_sessions; "
                "DELETE FROM chats; DELETE FROM portal_orgs"
            )
        store = PgPortalStore(pool)
        org = await store.create_org(OWNER)
        org_id = int(org["id"])
        await store.create_role(
            org_id,
            OWNER,
            "manager",
            "Менеджер",
            [portal.PERM_DASHBOARD, portal.PERM_SETTINGS, portal.PERM_CODES],
            now=AFTER_EPOCH,
        )
        invite = await store.create_invite_code(org_id, OWNER, "manager", now=AFTER_EPOCH)
        await store.redeem_code(invite["code"], MANAGER, now=AFTER_EPOCH + 1)

        with pytest.raises(portal.PortalError) as role_error:
            await store.create_role(
                org_id,
                MANAGER,
                "sneaky",
                "Тихушник",
                [portal.PERM_DASHBOARD, portal.PERM_MODERATE],
                now=AFTER_EPOCH + 2,
            )
        assert role_error.value.code == "forbidden"

        with pytest.raises(portal.PortalError) as invite_error:
            await store.create_invite_code(org_id, MANAGER, "admin", now=AFTER_EPOCH + 2)
        assert invite_error.value.code == "forbidden"

        # Invite-to-owner закрыт и для держателя moderate, если он не владелец.
        await store.create_role(
            org_id,
            OWNER,
            "deputy",
            "Заместитель",
            [portal.PERM_DASHBOARD, portal.PERM_MODERATE, portal.PERM_CODES],
            now=AFTER_EPOCH,
        )
        deputy_invite = await store.create_invite_code(org_id, OWNER, "deputy", now=AFTER_EPOCH)
        await store.redeem_code(deputy_invite["code"], DEPUTY, now=AFTER_EPOCH + 1)
        with pytest.raises(portal.PortalError) as owner_invite:
            await store.create_invite_code(org_id, DEPUTY, "owner", now=AFTER_EPOCH + 2)
        assert owner_invite.value.code == "forbidden"

        stale = await store.create_invite_code(
            org_id, OWNER, "admin", now=portal.MODERATE_INVITE_EPOCH - 10
        )
        with pytest.raises(portal.PortalError) as stale_error:
            await store.redeem_code(stale["code"], MEMBER, now=AFTER_EPOCH)
        assert stale_error.value.code == "code_reissue"
    finally:
        await pool.close()
