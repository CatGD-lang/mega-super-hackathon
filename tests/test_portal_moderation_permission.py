"""Право ``moderate``: исполнение действий через сайт — отдельно от карантина.

Карточка SYNC-PERMS: у панели появляется собственное явное право
``portal.PERM_MODERATE = 'moderate'`` для write-действий сайта (удаление,
предупреждение, бан). Оно НЕ является ``PERM_QUARANTINE``: карантин остаётся
только чтением очереди ручной проверки.

Безопасная модель без magic-date: ``moderate`` НЕ входит ни в один пресет и не
наследуется старыми ролями. Его получает только фактический владелец
(``portal_orgs.owner_telegram_id``) — вычисляется при проверке прав; формальный
участник с ``role_key=owner`` или пресетом ``admin`` его НЕ получает. Прочие
получают ``moderate`` лишь через явную кастомную роль с ``moderate``, созданную
уже уполномоченным лицом (роли неизменяемы — отдельного update/upsert нет).

Роль-пресет ``owner`` нельзя выдать приглашением (только адресным connect-кодом
с проверкой привязки ``telegram_id``); уже выписанные invite-коды на ``owner``
не погашаются никогда. Обычные старые инвайты на ``admin``/``viewer`` работают,
но нового права ``moderate`` не дают.

SQLite-права вычисляются в ``app/services/portal.py``; PG-бэкенд импортирует те
же ``PRESETS``/``ALL_PERMS`` и дублирует те же проверки, поэтому DDL/миграций не
нужно. PG-тесты ниже уходят в skip без ``SHIELD_PG_DSN`` (live PG не запускаем).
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
FORMAL_OWNER = 507

NOW = 1_700_000_000


async def _seed_org(db) -> int:
    """Организация с владельцем; аккаунты не нужны — код погашается без пароля."""
    org = await portal.create_org(db, OWNER)
    return int(org["id"])


async def _add_member(db, org_id: int, telegram_id: int, role_key: str) -> None:
    """Добавить участника обычным инвайт-кодом (без ручных INSERT)."""
    issued = await portal.create_invite_code(db, org_id, OWNER, role_key, now=NOW)
    await portal.redeem_code(db, issued["code"], telegram_id, now=NOW + 1)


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


async def _insert_member_row(db, org_id: int, telegram_id: int, role_key: str) -> None:
    """Прямая запись участника: имитирует состояние БД до введения правила."""
    await db.execute(
        "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) VALUES (?, ?, ?, ?)",
        (org_id, telegram_id, role_key, NOW),
    )
    await db.commit()


async def _insert_code_row(
    db,
    *,
    code: str,
    org_id: int,
    kind: str,
    role_key: str,
    created_at: int,
    expires_at: int,
    telegram_id: int | None = None,
) -> None:
    """Прямая запись кода: имитирует уже выписанный до раскатки код."""
    await db.execute(
        "INSERT INTO portal_codes(code, org_id, kind, role_key, telegram_id, "
        "created_at, expires_at, used_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
        (code, org_id, kind, role_key, telegram_id, created_at, expires_at),
    )
    await db.commit()


# --- Контракт права и пресетов ------------------------------------------------


def test_moderate_is_own_permission_not_quarantine() -> None:
    assert portal.PERM_MODERATE == "moderate"
    assert portal.PERM_QUARANTINE == "quarantine"
    assert portal.PERM_MODERATE in portal.ALL_PERMS
    assert portal.PERM_QUARANTINE in portal.ALL_PERMS
    # Карантин и исполнение действий — разные права, не псевдонимы.
    assert portal.PERM_MODERATE != portal.PERM_QUARANTINE


def test_no_preset_grants_moderate() -> None:
    """Ни один пресет (в т.ч. owner/admin) не содержит ``moderate`` автоматически."""
    for key in portal.PRESET_ORDER:
        assert portal.PERM_MODERATE not in portal.PRESETS[key]["perms"], key
    assert portal.PERM_MODERATE not in portal.PRESET_PERMS
    # Наборы наблюдателя/админа не разъехались по прочим правам.
    assert portal.PRESETS["viewer"]["perms"] == (
        portal.PERM_DASHBOARD,
        portal.PERM_JOURNAL,
        portal.PERM_CHATS,
    )
    assert portal.PERM_SETTINGS in portal.PRESETS["admin"]["perms"]
    assert portal.PERM_MODERATE not in portal.PRESETS["admin"]["perms"]


# --- Кто реально получает moderate -------------------------------------------


async def test_actual_owner_can_execute(db) -> None:
    """Фактический владелец получает ``moderate`` при проверке, хоть в пресете его нет."""
    org_id = await _seed_org(db)
    assert portal.PERM_MODERATE not in portal.PRESETS["owner"]["perms"]
    perms = await portal.member_permissions(db, org_id, OWNER)
    assert portal.PERM_MODERATE in perms
    await portal.ensure_moderate_permission(db, org_id, OWNER)


async def test_admin_preset_cannot_execute(db) -> None:
    """Пресет ``admin`` больше не даёт права исполнения действий."""
    org_id = await _seed_org(db)
    await _add_member(db, org_id, ADMIN_MEMBER, "admin")

    perms = await portal.member_permissions(db, org_id, ADMIN_MEMBER)
    assert portal.PERM_SETTINGS in perms  # админ по-прежнему управляет настройками
    assert portal.PERM_MODERATE not in perms
    with pytest.raises(portal.PortalError) as error:
        await portal.ensure_moderate_permission(db, org_id, ADMIN_MEMBER)
    assert error.value.code == "forbidden"


async def test_formal_owner_role_member_without_ownership_cannot_execute(db) -> None:
    """Старый участник с ``role_key=owner``, но не владелец, права не получает."""
    org_id = await _seed_org(db)
    await _insert_member_row(db, org_id, FORMAL_OWNER, "owner")

    perms = await portal.member_permissions(db, org_id, FORMAL_OWNER)
    assert portal.PERM_SETTINGS in perms  # остальные права owner-пресета есть
    assert portal.PERM_MODERATE not in perms
    with pytest.raises(portal.PortalError):
        await portal.ensure_moderate_permission(db, org_id, FORMAL_OWNER)

    # Из этого нельзя вырастить moderate: нет права — нет создания роли/инвайта.
    with pytest.raises(portal.PortalError) as role_error:
        await portal.create_role(
            db,
            org_id,
            FORMAL_OWNER,
            "sneaky",
            "Тихушник",
            [portal.PERM_DASHBOARD, portal.PERM_MODERATE],
        )
    assert role_error.value.code == "forbidden"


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
    """Единственный путь для не-владельца — явная кастомная роль с ``moderate``."""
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
    assert portal.PERM_MODERATE in await portal.member_permissions(db, org_id, MEMBER)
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


async def test_codes_without_moderate_cannot_invite_to_moderate_role(db) -> None:
    """``PERM_CODES`` без ``moderate`` не зовёт в роль с ``moderate``."""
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

    with pytest.raises(portal.PortalError) as error:
        await portal.create_invite_code(db, org_id, MANAGER, "moder", now=NOW)
    assert error.value.code == "forbidden"

    # admin больше не несёт moderate — приглашение в него не эскалирует moderate.
    admin_invite = await portal.create_invite_code(db, org_id, MANAGER, "admin", now=NOW)
    await portal.redeem_code(db, admin_invite["code"], OTHER_MEMBER, now=NOW + 1)
    assert portal.PERM_MODERATE not in await portal.member_permissions(db, org_id, OTHER_MEMBER)

    # Роль без moderate менеджер приглашает как раньше.
    issued = await portal.create_invite_code(db, org_id, MANAGER, "viewer", now=NOW)
    assert issued["role_key"] == "viewer"


async def test_owner_role_invite_forbidden_for_everyone(db) -> None:
    """Спец-роль ``owner`` приглашением не выдаётся — даже самому владельцу."""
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

    for caller in (OWNER, DEPUTY):
        with pytest.raises(portal.PortalError) as error:
            await portal.create_invite_code(db, org_id, caller, "owner", now=NOW)
        assert error.value.code == "forbidden"

    # Заместитель с moderate зовёт в обычную роль с moderate — это разрешено.
    issued = await portal.create_invite_code(db, org_id, DEPUTY, "deputy", now=NOW)
    assert issued["role_key"] == "deputy"


async def test_connect_code_grants_owner_and_moderate_only_to_bound_owner(db) -> None:
    """Штатный путь владельца — connect-код с привязкой; он даёт ``moderate``."""
    org_id = await _seed_org(db)

    with pytest.raises(portal.PortalError):
        await portal.create_connect_code(db, org_id, OTHER_MEMBER, now=NOW)

    code = await portal.create_connect_code(db, org_id, OWNER, now=NOW)
    # Чужой не погасит: код привязан к telegram_id владельца.
    with pytest.raises(portal.PortalError) as error:
        await portal.redeem_code(db, code["code"], OTHER_MEMBER, now=NOW + 1)
    assert error.value.code == "code_invalid"

    redeemed = await portal.redeem_code(db, code["code"], OWNER, now=NOW + 2)
    assert redeemed["role_key"] == "owner"
    assert portal.PERM_MODERATE in await portal.member_permissions(db, org_id, OWNER)


async def test_redeem_owner_invite_forbidden_regardless_of_time(db) -> None:
    """Legacy invite на ``owner`` не погашается никогда и не сжигается."""
    org_id = await _seed_org(db)

    for created_at in (1000, NOW):  # и «очень старый», и «свежий» — оба запрещены
        code = f"OWN{created_at:07d}"
        await _insert_code_row(
            db,
            code=code,
            org_id=org_id,
            kind="invite",
            role_key="owner",
            created_at=created_at,
            expires_at=created_at + portal.INVITE_CODE_TTL,
        )
        with pytest.raises(portal.PortalError) as error:
            await portal.redeem_code(db, code, MEMBER, now=created_at + 10)
        assert error.value.code == "code_owner_invite"
        async with db.execute("SELECT used_at FROM portal_codes WHERE code = ?", (code,)) as cur:
            assert (await cur.fetchone())["used_at"] is None

    # Обычные старые invite на admin/viewer работают, но moderate не дают.
    for role_key, code in (("admin", "OLDADMIN1"), ("viewer", "OLDVIEWER1")):
        await _insert_code_row(
            db,
            code=code,
            org_id=org_id,
            kind="invite",
            role_key=role_key,
            created_at=1000,
            expires_at=1000 + portal.INVITE_CODE_TTL,
        )
        redeemed = await portal.redeem_code(db, code, MEMBER, now=1010)
        assert redeemed["role_key"] == role_key
        assert portal.PERM_MODERATE not in await portal.member_permissions(db, org_id, MEMBER)


# --- Паритет с PG (без live PG) -----------------------------------------------


def test_pg_portal_reuses_same_presets_and_permission_list() -> None:
    """PG-бэкенд берёт ``PRESETS``/``ALL_PERMS`` отсюда — паритет без PG-правок."""
    pg_portal = pytest.importorskip("app.db.pg.portal", reason="PG-бэкенд требует asyncpg")
    assert pg_portal.PRESETS is portal.PRESETS
    assert tuple(pg_portal.ALL_PERMS) == portal.ALL_PERMS
    assert portal.PERM_MODERATE in pg_portal.ALL_PERMS
    for key in portal.PRESET_ORDER:
        assert portal.PERM_MODERATE not in pg_portal.PRESETS[key]["perms"]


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

        # Владелец получает moderate, пресет admin — нет.
        assert portal.PERM_MODERATE in await store.member_permissions(org_id, OWNER)
        admin_invite = await store.create_invite_code(org_id, OWNER, "admin", now=NOW)
        await store.redeem_code(admin_invite["code"], ADMIN_MEMBER, now=NOW + 1)
        assert portal.PERM_MODERATE not in await store.member_permissions(org_id, ADMIN_MEMBER)

        # Формальный member role=owner без владения не получает moderate.
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
                "VALUES ($1, $2, 'owner', $3)",
                org_id,
                FORMAL_OWNER,
                NOW,
            )
        assert portal.PERM_MODERATE not in await store.member_permissions(org_id, FORMAL_OWNER)

        # Менеджер без moderate не создаёт moderate-роль и не зовёт в неё.
        await store.create_role(
            org_id,
            OWNER,
            "manager",
            "Менеджер",
            [portal.PERM_DASHBOARD, portal.PERM_SETTINGS, portal.PERM_CODES],
            now=NOW,
        )
        mgr_invite = await store.create_invite_code(org_id, OWNER, "manager", now=NOW)
        await store.redeem_code(mgr_invite["code"], MANAGER, now=NOW + 1)

        with pytest.raises(portal.PortalError) as role_error:
            await store.create_role(
                org_id,
                MANAGER,
                "sneaky",
                "Тихушник",
                [portal.PERM_DASHBOARD, portal.PERM_MODERATE],
                now=NOW + 2,
            )
        assert role_error.value.code == "forbidden"

        await store.create_role(
            org_id,
            OWNER,
            "moder",
            "Модератор",
            [portal.PERM_DASHBOARD, portal.PERM_MODERATE],
            now=NOW,
        )
        with pytest.raises(portal.PortalError) as invite_error:
            await store.create_invite_code(org_id, MANAGER, "moder", now=NOW + 2)
        assert invite_error.value.code == "forbidden"

        # Приглашение на спец-роль owner запрещено даже владельцу.
        with pytest.raises(portal.PortalError) as owner_invite:
            await store.create_invite_code(org_id, OWNER, "owner", now=NOW + 2)
        assert owner_invite.value.code == "forbidden"

        # Legacy invite на owner не погашается и не сжигается.
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO portal_codes(code, org_id, kind, role_key, telegram_id, "
                "created_at, expires_at, used_at) "
                "VALUES ('PGOWNER1', $1, 'invite', 'owner', NULL, $2, $3, NULL)",
                org_id,
                1000,
                1000 + portal.INVITE_CODE_TTL,
            )
        with pytest.raises(portal.PortalError) as stale_error:
            await store.redeem_code("PGOWNER1", MEMBER, now=1010)
        assert stale_error.value.code == "code_owner_invite"

        # Обычный старый invite на viewer работает и moderate не даёт.
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO portal_codes(code, org_id, kind, role_key, telegram_id, "
                "created_at, expires_at, used_at) "
                "VALUES ('PGVIEWER1', $1, 'invite', 'viewer', NULL, $2, $3, NULL)",
                org_id,
                1000,
                1000 + portal.INVITE_CODE_TTL,
            )
        redeemed = await store.redeem_code("PGVIEWER1", OTHER_MEMBER, now=1010)
        assert redeemed["role_key"] == "viewer"
        assert portal.PERM_MODERATE not in await store.member_permissions(org_id, OTHER_MEMBER)
    finally:
        await pool.close()
