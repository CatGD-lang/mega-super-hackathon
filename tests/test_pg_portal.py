"""Тесты ``PgPortalStore`` на живом PostgreSQL (нужен ``SHIELD_PG_DSN``).

Проверяется паритет с эталоном ``app/services/portal.py``/``SqlitePortalStore``
и то, что нельзя проверить на SQLite-демо: атомарность погашения кода и лимит
организаций при реальной конкуренции, а также то, что в БД лежит хэш токена
сессии, а не сам токен.

Без ``SHIELD_PG_DSN`` весь модуль уходит в skip.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from app.db.contract.protocol import PortalStore
from app.db.pg.portal import PgPortalStore
from app.services.portal import MAX_ORGS_PER_OWNER, SESSION_TTL, PortalError
from tests.pg_support import PG_DSN, available

NOW = 1_700_000_000
OWNER = 555_000_111
GUEST = 555_000_222
CHAT = -1_001_234_567_890
OWNER_EMAIL = "owner@example.com"
GUEST_EMAIL = "guest@example.com"
OWNER_PASSWORD = "Str0ng-Pass!42"

pytestmark = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")

_SCHEMA_FILE = Path(__file__).resolve().parents[1] / "db" / "pg" / "schema.sql"
_SCHEMA_CACHE: list[str] = []


def _schema_sql() -> str:
    """``db/pg/schema.sql`` читается один раз: диск медленный, а файл большой."""
    if not _SCHEMA_CACHE:
        _SCHEMA_CACHE.append(_SCHEMA_FILE.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE[0]


#: Портал-таблицы плюс ``chats`` (её трогают ``create_org``/``link_chat``).
#: Именно ``DELETE``, а не ``TRUNCATE``: сервер PG общий с другими наборами
#: тестов, а ``TRUNCATE`` требует ``ACCESS EXCLUSIVE`` и под чужой нагрузкой
#: может ждать блокировку минутами. ``DELETE`` берёт ``ROW EXCLUSIVE`` и
#: укладывается в миллисекунды. Порядок — от зависимых таблиц к родителям.
_RESET_SQL = (
    "DELETE FROM portal_codes; "
    "DELETE FROM portal_roles; "
    "DELETE FROM portal_members; "
    "DELETE FROM portal_sessions; "
    "DELETE FROM chats; "
    "DELETE FROM portal_orgs; "
    "DELETE FROM portal_accounts"
)


async def _apply_schema() -> None:
    """Накатить ``db/pg/schema.sql`` (идемпотентно, множественные стейтменты)."""
    conn = await asyncpg.connect(PG_DSN, timeout=60)
    try:
        await asyncio.wait_for(conn.execute(_schema_sql()), timeout=300)
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def pg_schema() -> Iterator[None]:
    """Схема накатывается один раз за сессию: DDL на медленном диске дорог."""
    asyncio.run(_apply_schema())
    yield


@pytest_asyncio.fixture
async def pool(pg_schema: None) -> AsyncIterator[asyncpg.Pool]:
    """Пул к тестовой БД; схема уже накатана сессионной фикстурой.

    Таймауты с запасом: диск и сервер PG делят с другими наборами тестов,
    поэтому сброс таблиц иногда ждёт десятки секунд.
    """
    created = await asyncio.wait_for(
        asyncpg.create_pool(PG_DSN, min_size=2, max_size=10, command_timeout=120), timeout=180
    )
    try:
        async with created.acquire() as conn:
            await asyncio.wait_for(conn.execute(_RESET_SQL), timeout=180)
        yield created
    finally:
        await asyncio.wait_for(created.close(), timeout=120)


@pytest_asyncio.fixture
async def portal(pool: asyncpg.Pool) -> PgPortalStore:
    return PgPortalStore(pool)


@pytest_asyncio.fixture
async def owner(portal: PgPortalStore) -> int:
    await portal.register_account(OWNER, OWNER_EMAIL, OWNER_PASSWORD, now=NOW)
    return OWNER


def _error(exc_info: pytest.ExceptionInfo[BaseException]) -> str:
    """Код ``PortalError`` из перехваченного исключения."""
    error = exc_info.value
    assert isinstance(error, PortalError), f"ожидался PortalError, получено {error!r}"
    return error.code


# --- контракт ---------------------------------------------------------------


async def test_implements_portal_store_protocol(pool: asyncpg.Pool) -> None:
    assert isinstance(PgPortalStore(pool), PortalStore)


# --- аккаунты ---------------------------------------------------------------


async def test_register_and_authenticate(
    portal: PgPortalStore, owner: int, pool: asyncpg.Pool
) -> None:
    assert await portal.authenticate(OWNER, OWNER_PASSWORD) == OWNER

    with pytest.raises(PortalError) as wrong_password:
        await portal.authenticate(OWNER, "Wr0ng-Pass!99")
    assert _error(wrong_password) == "bad_credentials"

    with pytest.raises(PortalError) as unknown:
        await portal.authenticate(GUEST, OWNER_PASSWORD)
    assert _error(unknown) == "bad_credentials"

    with pytest.raises(PortalError) as duplicate:
        await portal.register_account(OWNER, "second@example.com", OWNER_PASSWORD, now=NOW)
    assert _error(duplicate) == "account_exists"

    with pytest.raises(PortalError) as weak:
        await portal.register_account(GUEST, GUEST_EMAIL, "short1", now=NOW)
    assert _error(weak) == "weak_password"

    with pytest.raises(PortalError) as bad_id:
        await portal.register_account(0, GUEST_EMAIL, OWNER_PASSWORD, now=NOW)
    assert _error(bad_id) == "bad_telegram_id"

    with pytest.raises(PortalError) as bad_email:
        await portal.register_account(GUEST, "not-an-email", OWNER_PASSWORD, now=NOW)
    assert _error(bad_email) == "bad_email"

    with pytest.raises(PortalError) as duplicate_email:
        await portal.register_account(GUEST, " OWNER@example.com ", OWNER_PASSWORD, now=NOW)
    assert _error(duplicate_email) == "email_exists"

    async with pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT password_hash FROM portal_accounts WHERE telegram_id = $1", OWNER
        )
        created_at = await conn.fetchval(
            "SELECT created_at FROM portal_accounts WHERE telegram_id = $1", OWNER
        )
        email = await conn.fetchval(
            "SELECT email FROM portal_accounts WHERE telegram_id = $1", OWNER
        )
    assert stored.startswith("$argon2id$")
    assert "Str0ng-Pass!42" not in stored
    assert created_at == NOW
    assert email == OWNER_EMAIL


async def test_login_by_email_and_get_account_email(
    portal: PgPortalStore, owner: int, pool: asyncpg.Pool
) -> None:
    """Вход по email (регистр/пробелы не важны) и email в профиле."""
    assert await portal.authenticate(OWNER_EMAIL, OWNER_PASSWORD) == OWNER
    assert await portal.authenticate(f"  {OWNER_EMAIL.upper()} ", OWNER_PASSWORD) == OWNER
    assert await portal.authenticate(str(OWNER), OWNER_PASSWORD) == OWNER
    assert await portal.get_account_email(OWNER) == OWNER_EMAIL

    with pytest.raises(PortalError) as unknown_email:
        await portal.authenticate("nobody@example.com", OWNER_PASSWORD)
    assert _error(unknown_email) == "bad_credentials"

    with pytest.raises(PortalError) as garbage:
        await portal.authenticate("without-at", OWNER_PASSWORD)
    assert _error(garbage) == "bad_credentials"

    # Старый аккаунт без почты (row-level: колонка nullable) входит по ID.
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) "
            "SELECT $1, password_hash, $2 FROM portal_accounts WHERE telegram_id = $3",
            GUEST,
            NOW,
            OWNER,
        )
    assert await portal.authenticate(GUEST, OWNER_PASSWORD) == GUEST
    assert await portal.get_account_email(GUEST) is None
    with pytest.raises(PortalError) as no_email:
        await portal.authenticate(GUEST_EMAIL, OWNER_PASSWORD)
    assert _error(no_email) == "bad_credentials"


async def test_register_email_unique_index_catches_race(
    portal: PgPortalStore, owner: int
) -> None:
    """Параллельные регистрации одного email — ровно один успех (409-код)."""
    results = await asyncio.gather(
        *[
            portal.register_account(GUEST + i, "race@example.com", OWNER_PASSWORD, now=NOW)
            for i in range(4)
        ],
        return_exceptions=True,
    )
    created = [row for row in results if row is None]
    failed = [row for row in results if isinstance(row, BaseException)]
    assert len(created) == 1, "email должен достаться ровно одному аккаунту"
    assert all(_error_info(row) == "email_exists" for row in failed)


# --- организации ------------------------------------------------------------


async def test_org_limit_and_views(portal: PgPortalStore, owner: int) -> None:
    orgs = [await portal.create_org(OWNER, now=NOW + i) for i in range(MAX_ORGS_PER_OWNER)]
    assert [org["name"] for org in orgs[:2]] == ["Организация 1", "Организация 2"]
    assert len({org["id"] for org in orgs}) == MAX_ORGS_PER_OWNER

    with pytest.raises(PortalError) as limit:
        await portal.create_org(OWNER, name="Одиннадцатая", now=NOW + 100)
    assert _error(limit) == "org_limit"

    listed = await portal.list_orgs(OWNER)
    assert [org["id"] for org in listed] == [org["id"] for org in orgs]
    assert all(org["role_key"] == "owner" for org in listed)
    assert all(org["is_owner"] is True for org in listed)
    assert all(org["chats_total"] == 0 for org in listed)

    assert await portal.get_org(orgs[0]["id"]) == orgs[0]
    assert await portal.get_org(10**9) is None
    assert await portal.get_membership(orgs[0]["id"], OWNER) == "owner"
    assert await portal.get_membership(orgs[0]["id"], GUEST) is None

    # Чужой аккаунт организаций не видит; явное имя переопределяет шаблон.
    assert await portal.list_orgs(GUEST) == []
    named = await portal.create_org(GUEST, name="  Своя  ", now=NOW)
    assert named["name"] == "Своя"
    assert named["owner_telegram_id"] == GUEST


async def test_org_limit_survives_concurrent_creation(portal: PgPortalStore, owner: int) -> None:
    for i in range(MAX_ORGS_PER_OWNER - 1):
        await portal.create_org(OWNER, now=NOW + i)

    results = await asyncio.gather(
        *[portal.create_org(OWNER, now=NOW + 50 + i) for i in range(4)],
        return_exceptions=True,
    )
    created = [row for row in results if isinstance(row, dict)]
    failed = [row for row in results if isinstance(row, BaseException)]
    assert len(created) == 1, f"конкурентно создалось {len(created)} организаций на границе"
    assert all(_error_info(row) == "org_limit" for row in failed)
    assert len(await portal.list_orgs(OWNER)) == MAX_ORGS_PER_OWNER


async def test_org_limit_with_many_parallel_requests(portal: PgPortalStore) -> None:
    await portal.register_account(OWNER, OWNER_EMAIL, OWNER_PASSWORD, now=NOW)
    results = await asyncio.gather(
        *[portal.create_org(OWNER, now=NOW + i) for i in range(MAX_ORGS_PER_OWNER + 2)],
        return_exceptions=True,
    )
    created = [row for row in results if isinstance(row, dict)]
    assert len(created) == MAX_ORGS_PER_OWNER
    assert len([row for row in results if isinstance(row, BaseException)]) == 2
    assert len(await portal.list_orgs(OWNER)) == MAX_ORGS_PER_OWNER


def _error_info(exc: BaseException) -> str:
    assert isinstance(exc, PortalError), f"ожидался PortalError, получено {exc!r}"
    return exc.code


# --- коды подключения и приглашения ----------------------------------------


async def test_connect_code_single_use(portal: PgPortalStore, owner: int) -> None:
    org = await portal.create_org(OWNER, name="Орг", now=NOW)
    code = await portal.create_connect_code(org["id"], OWNER, now=NOW)
    assert code["kind"] == "connect"
    assert code["role_key"] == "owner"
    assert code["ttl"] == 300
    assert code["expires_at"] == NOW + 300
    assert len(code["code"]) == 8

    # Код нормализуется: регистр и пробелы не важны.
    redeemed = await portal.redeem_code(f"  {code['code'].lower()}  ", OWNER, now=NOW + 10)
    assert redeemed["org"]["id"] == org["id"]
    assert redeemed["role_key"] == "owner"

    with pytest.raises(PortalError) as reused:
        await portal.redeem_code(code["code"], OWNER, now=NOW + 20)
    assert _error(reused) == "code_used"

    with pytest.raises(PortalError) as unknown:
        await portal.redeem_code("DEADBEEF", OWNER, now=NOW)
    assert _error(unknown) == "code_invalid"

    # Код подключения выдаёт только владелец и только для своего аккаунта.
    with pytest.raises(PortalError) as not_owner:
        await portal.create_connect_code(org["id"], GUEST, now=NOW)
    assert _error(not_owner) == "forbidden"
    with pytest.raises(PortalError) as no_org:
        await portal.create_connect_code(10**9, OWNER, now=NOW)
    assert _error(no_org) == "forbidden"

    personal = await portal.create_connect_code(org["id"], OWNER, now=NOW)
    with pytest.raises(PortalError) as alien:
        await portal.redeem_code(personal["code"], GUEST, now=NOW + 1)
    assert _error(alien) == "code_invalid"
    # ... а сам владелец свой код ещё погасить может.
    assert (await portal.redeem_code(personal["code"], OWNER, now=NOW + 2))["org"]["id"] == (
        org["id"]
    )


async def test_expired_code_is_invalid(portal: PgPortalStore, owner: int) -> None:
    org = await portal.create_org(OWNER, name="Орг", now=NOW)
    code = await portal.create_invite_code(org["id"], OWNER, "viewer", now=NOW, ttl=60)
    assert code["expires_at"] == NOW + 60

    # Ровно на границе expires_at код уже недействителен (`expires_at > now`).
    with pytest.raises(PortalError) as expired:
        await portal.redeem_code(code["code"], GUEST, now=NOW + 60)
    assert _error(expired) == "code_expired"

    # Просроченный код не «сгорает»: used_at остаётся пустым.
    with pytest.raises(PortalError):
        await portal.redeem_code(code["code"], GUEST, now=NOW + 61)


async def test_invite_code_requires_permission_and_role(portal: PgPortalStore, owner: int) -> None:
    org = await portal.create_org(OWNER, name="Орг", now=NOW)
    with pytest.raises(PortalError) as missing_role:
        await portal.create_invite_code(org["id"], OWNER, "no_such_role", now=NOW)
    assert _error(missing_role) == "role_missing"

    # Наблюдатель права «codes» не имеет и приглашений выдавать не может.
    invite = await portal.create_invite_code(org["id"], OWNER, "viewer", now=NOW)
    await portal.redeem_code(invite["code"], GUEST, now=NOW + 1)
    with pytest.raises(PortalError) as forbidden:
        await portal.create_invite_code(org["id"], GUEST, "viewer", now=NOW + 2)
    assert _error(forbidden) == "forbidden"


async def test_concurrent_redeem_has_exactly_one_winner(portal: PgPortalStore, owner: int) -> None:
    org = await portal.create_org(OWNER, name="Орг", now=NOW)
    invite = await portal.create_invite_code(org["id"], OWNER, "analyst", now=NOW)

    results = await asyncio.gather(
        portal.redeem_code(invite["code"], GUEST, now=NOW + 5),
        portal.redeem_code(invite["code"], GUEST + 1, now=NOW + 5),
        return_exceptions=True,
    )
    winners = [row for row in results if isinstance(row, dict)]
    losers = [row for row in results if isinstance(row, BaseException)]
    assert len(winners) == 1, "код сработал дважды"
    assert [row["role_key"] for row in winners] == ["analyst"]
    assert [_error_info(row) for row in losers] == ["code_used"]

    # Двойной клик одного и того же пользователя — тоже ровно один успех.
    again = await portal.create_invite_code(org["id"], OWNER, "viewer", now=NOW + 6)
    same_user = await asyncio.gather(
        portal.redeem_code(again["code"], GUEST + 2, now=NOW + 7),
        portal.redeem_code(again["code"], GUEST + 2, now=NOW + 7),
        return_exceptions=True,
    )
    assert len([row for row in same_user if isinstance(row, dict)]) == 1
    assert len([row for row in same_user if isinstance(row, BaseException)]) == 1

    members = await portal.members(org["id"])
    assert sorted(row["telegram_id"] for row in members) == sorted([OWNER, GUEST, GUEST + 2])


# --- сессии -----------------------------------------------------------------


async def test_session_lifecycle(portal: PgPortalStore, owner: int, pool: asyncpg.Pool) -> None:
    org = await portal.create_org(OWNER, name="Орг", now=NOW)
    token = await portal.create_session(OWNER, active_org_id=org["id"], now=NOW)
    assert isinstance(token, str) and len(token) >= 32

    resolved = await portal.resolve_session(token, now=NOW)
    assert resolved == {"token": token, "telegram_id": OWNER, "active_org_id": org["id"]}

    # В БД — только хэш токена: дамп базы не даёт готовых cookie.
    async with pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT token FROM portal_sessions WHERE telegram_id = $1", OWNER
        )
        expires_at = await conn.fetchval(
            "SELECT expires_at FROM portal_sessions WHERE telegram_id = $1", OWNER
        )
    assert stored == hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert stored != token
    assert expires_at == NOW + SESSION_TTL

    # Просроченная сессия не резолвится (и не удаляется здесь — только в purge).
    assert await portal.resolve_session(token, now=NOW + 10**9) is None
    assert await portal.resolve_session("", now=NOW) is None
    assert await portal.resolve_session("мусор", now=NOW) is None

    # active_org_id переключается и переживает повторный резолв.
    other = await portal.create_org(OWNER, name="Другая", now=NOW + 1)
    await portal.select_org(token, other["id"], OWNER)
    assert (await portal.resolve_session(token, now=NOW + 2))["active_org_id"] == other["id"]

    stranger_org = await portal.create_org(GUEST, name="Чужая", now=NOW + 3)
    with pytest.raises(PortalError) as forbidden:
        await portal.select_org(token, stranger_org["id"], OWNER)
    assert _error(forbidden) == "forbidden"

    await portal.destroy_session(token)
    assert await portal.resolve_session(token, now=NOW) is None


async def test_purge_expired_sessions(portal: PgPortalStore) -> None:
    first = await portal.create_session(GUEST, now=NOW)
    second = await portal.create_session(GUEST, now=NOW + 1)
    assert await portal.purge_expired_sessions(now=NOW + 2) == 0
    assert await portal.purge_expired_sessions(now=NOW + 10**9) == 2
    assert await portal.resolve_session(first, now=NOW) is None
    assert await portal.resolve_session(second, now=NOW) is None


# --- роли и участники -------------------------------------------------------


async def test_roles_and_permissions(portal: PgPortalStore, owner: int) -> None:
    org = await portal.create_org(OWNER, name="Орг", now=NOW)
    preset_keys = [row["key"] for row in await portal.list_roles(org["id"])]
    assert preset_keys == ["owner", "admin", "analyst", "viewer"]
    assert await portal.role_permissions(org["id"], "viewer") == ["dashboard", "journal", "chats"]
    assert await portal.role_permissions(org["id"], "no_such_role") == []

    created = await portal.create_role(
        org["id"],
        OWNER,
        " Auditor ",
        "Аудитор",
        ["dashboard", "journal", "dashboard", "nope"],
        now=NOW + 1,
    )
    assert created == {
        "key": "auditor",
        "name": "Аудитор",
        "perms": ["dashboard", "journal"],
        "preset": False,
    }
    roles = await portal.list_roles(org["id"])
    assert [row["key"] for row in roles][-1] == "auditor"
    assert roles[-1]["preset"] is False
    assert await portal.role_permissions(org["id"], "auditor") == ["dashboard", "journal"]

    with pytest.raises(PortalError) as duplicate:
        await portal.create_role(org["id"], OWNER, "auditor", "Ещё", ["journal"], now=NOW + 2)
    assert _error(duplicate) == "role_exists"

    with pytest.raises(PortalError) as preset:
        await portal.create_role(org["id"], OWNER, "admin", "Админ", ["journal"], now=NOW + 2)
    assert _error(preset) == "role_exists"

    with pytest.raises(PortalError) as bad_key:
        await portal.create_role(org["id"], OWNER, "роль!", "Плохая", ["journal"], now=NOW + 2)
    assert _error(bad_key) == "bad_role"

    with pytest.raises(PortalError) as empty:
        await portal.create_role(org["id"], OWNER, "empty", "Пустая", ["nope"], now=NOW + 2)
    assert _error(empty) == "bad_role"

    # Создавать роли может только участник с правом settings.
    with pytest.raises(PortalError) as not_member:
        await portal.create_role(org["id"], GUEST, "helper", "Помощник", ["journal"], now=NOW + 2)
    assert _error(not_member) == "forbidden"

    # Кастомная роль работает в приглашении и в правах участника.
    invite = await portal.create_invite_code(org["id"], OWNER, "auditor", now=NOW + 3)
    await portal.redeem_code(invite["code"], GUEST, now=NOW + 4)
    assert await portal.get_membership(org["id"], GUEST) == "auditor"
    assert await portal.member_permissions(org["id"], GUEST) == ["dashboard", "journal"]
    assert await portal.member_permissions(org["id"], GUEST + 9) == []

    await portal.ensure_permission(org["id"], OWNER, "settings")
    with pytest.raises(PortalError) as forbidden:
        await portal.ensure_permission(org["id"], GUEST, "settings")
    assert _error(forbidden) == "forbidden"

    # Повторное погашение приглашения той же роли меняет роль, а не плодит строки.
    second = await portal.create_invite_code(org["id"], OWNER, "viewer", now=NOW + 5)
    await portal.redeem_code(second["code"], GUEST, now=NOW + 6)
    assert await portal.get_membership(org["id"], GUEST) == "viewer"
    members = await portal.members(org["id"])
    assert [(row["telegram_id"], row["role_key"]) for row in members] == [
        (OWNER, "owner"),
        (GUEST, "viewer"),
    ]
    assert members[0]["created_at"] == NOW


# --- привязка чатов ---------------------------------------------------------


async def test_link_chat(portal: PgPortalStore, owner: int, pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO chats(chat_id, title, created_at, updated_at) VALUES ($1, 'Чат', $2, $2)",
            CHAT,
            NOW,
        )

    # Организации ещё нет: запоминаем автора, org_id остаётся пустым.
    assert await portal.link_chat(CHAT, OWNER, now=NOW) is None
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT added_by, org_id FROM chats WHERE chat_id = $1", CHAT)
    assert row["added_by"] == OWNER
    assert row["org_id"] is None

    # Создание организации подхватывает чаты, добавленные этим пользователем.
    org = await portal.create_org(OWNER, name="Орг", now=NOW + 1)
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT org_id FROM chats WHERE chat_id = $1", CHAT)
        await conn.execute(
            "INSERT INTO chats(chat_id, title, created_at, updated_at) "
            "VALUES ($1, 'Второй', $2, $2)",
            CHAT + 1,
            NOW,
        )
    assert row["org_id"] == org["id"]

    # Новый чат привязывается к последней организации владельца...
    assert await portal.link_chat(CHAT + 1, OWNER, now=NOW + 2) == org["id"]
    # ...но уже привязанный чат другую организацию не получает.
    newer = await portal.create_org(OWNER, name="Новая", now=NOW + 3)
    assert await portal.link_chat(CHAT + 1, OWNER, now=NOW + 4) == newer["id"]
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT org_id FROM chats WHERE chat_id = $1", CHAT + 1)
    assert row["org_id"] == org["id"]

    # Оба чата остались в первой организации (второй — несмотря на повторный
    # ``link_chat``), поэтому ``chats_total`` первой = 2, у новой — 0.
    listed = {row["id"]: row["chats_total"] for row in await portal.list_orgs(OWNER)}
    assert listed == {org["id"]: 2, newer["id"]: 0}
