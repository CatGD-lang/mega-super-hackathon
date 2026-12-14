"""Безопасность портала: Argon2id, перехэширование и дайджест токена сессии.

Проверяется то, что нашёл аудит R2 и что правил агент S1:

* ``portal.hash_password`` даёт Argon2id (а не прежний PBKDF2), старый формат
  продолжает проверяться и **перехэшируется при входе**;
* в ``portal_sessions.token`` лежит SHA-256 от токена (сырого токена в БД нет),
  дайджест совпадает с эталоном ``app/db/pg/portal.py``;
* TTL сессии берётся из ``app.services.auth`` (один источник истины).

Внешний контракт не меняется: cookie по-прежнему несёт сырой токен.
"""

from __future__ import annotations

import hashlib

import pytest

from app.services import auth, portal

OWNER = 101
GUEST = 202
PASSWORD = "CorrectHorse9"

LEGACY_ITERATIONS = 120_000
LEGACY_SALT = b"0123456789abcdef"


def _legacy_hash(password: str, iterations: int = LEGACY_ITERATIONS) -> str:
    """Собрать PBKDF2-хэш прежнего формата ``pbkdf2_sha256$iters$salt$hash``."""
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), LEGACY_SALT, iterations)
    return f"pbkdf2_sha256${iterations}${LEGACY_SALT.hex()}${digest.hex()}"


async def _seed_legacy_account(conn, telegram_id: int, password: str = PASSWORD) -> None:
    """Положить в ``portal_accounts`` аккаунт со старым PBKDF2-хэшем."""
    await conn.execute(
        "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) VALUES (?, ?, ?)",
        (telegram_id, _legacy_hash(password), 1000),
    )
    await conn.commit()


async def _stored_hash(conn, telegram_id: int) -> str:
    async with conn.execute(
        "SELECT password_hash FROM portal_accounts WHERE telegram_id = ?", (telegram_id,)
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    return str(row["password_hash"])


# --- Хэширование паролей ------------------------------------------------------


def test_hash_password_is_argon2id() -> None:
    stored = portal.hash_password(PASSWORD)
    assert stored.startswith("$argon2id$")
    assert "pbkdf2" not in stored
    assert PASSWORD not in stored


def test_hash_password_uses_unique_salt() -> None:
    first = portal.hash_password(PASSWORD)
    second = portal.hash_password(PASSWORD)
    assert first != second
    assert portal.verify_password(PASSWORD, first) is True
    assert portal.verify_password(PASSWORD, second) is True


def test_verify_password_accepts_only_correct_password() -> None:
    stored = portal.hash_password(PASSWORD)
    assert portal.verify_password(PASSWORD, stored) is True
    for wrong in ("CorrectHorse8", "correcthorse9", "", PASSWORD + " "):
        assert portal.verify_password(wrong, stored) is False


@pytest.mark.parametrize("broken", ["", "garbage", "pbkdf2_sha256$120000$aa$bb", None, 42])
def test_verify_password_survives_broken_hash(broken: object) -> None:
    """Битый или не тот тип — просто «не подходит», без исключений."""
    assert portal.verify_password(PASSWORD, broken) is False  # type: ignore[arg-type]


def test_legacy_pbkdf2_hash_still_verifies() -> None:
    """Старые аккаунты не ломаются: прежний формат читается."""
    stored = _legacy_hash(PASSWORD)
    assert portal.verify_password(PASSWORD, stored) is True
    assert portal.verify_password("WrongHorse9", stored) is False
    assert portal.password_needs_rehash(stored) is True


def test_password_needs_rehash_for_argon2id_is_false() -> None:
    stored = portal.hash_password(PASSWORD)
    assert portal.password_needs_rehash(stored) is False
    assert auth.needs_rehash(stored) is False


# --- Регистрация и вход -------------------------------------------------------


async def test_register_account_stores_argon2id(db) -> None:
    await portal.register_account(db, OWNER, "owner@example.com", PASSWORD)
    stored = await _stored_hash(db, OWNER)
    assert stored.startswith("$argon2id$")
    assert await portal.authenticate(db, OWNER, PASSWORD) == OWNER
    # Вход по email тоже работает.
    assert await portal.authenticate(db, "owner@example.com", PASSWORD) == OWNER


async def test_authenticate_upgrades_legacy_hash(db) -> None:
    """После успешного входа старый хэш заменяется на Argon2id."""
    await _seed_legacy_account(db, OWNER)
    assert (await _stored_hash(db, OWNER)).startswith("pbkdf2_sha256$")

    assert await portal.authenticate(db, OWNER, PASSWORD) == OWNER
    upgraded = await _stored_hash(db, OWNER)
    assert upgraded.startswith("$argon2id$")
    # Пароль остался тем же — вход по нему по-прежнему работает.
    assert await portal.authenticate(db, OWNER, PASSWORD) == OWNER


async def test_authenticate_does_not_rehash_argon2id(db) -> None:
    await portal.register_account(db, OWNER, "owner@example.com", PASSWORD)
    first = await _stored_hash(db, OWNER)

    assert await portal.authenticate(db, OWNER, PASSWORD) == OWNER
    assert await _stored_hash(db, OWNER) == first

    assert await portal.authenticate(db, OWNER, PASSWORD) == OWNER
    assert await _stored_hash(db, OWNER) == first


async def test_authenticate_keeps_legacy_hash_on_wrong_password(db) -> None:
    """Неверный пароль не должен перезаписывать хэш и не даёт входа."""
    await _seed_legacy_account(db, OWNER)
    with pytest.raises(portal.PortalError) as error:
        await portal.authenticate(db, OWNER, "WrongHorse9")
    assert error.value.code == "bad_credentials"
    assert (await _stored_hash(db, OWNER)).startswith("pbkdf2_sha256$")


# --- Стойкость пароля ---------------------------------------------------------


@pytest.mark.parametrize("leaked", ["12345678", "password", "qwerty123", "PASSWORD1"])
def test_check_password_strength_rejects_leaked_password(leaked: str) -> None:
    with pytest.raises(portal.PortalError) as error:
        portal.check_password_strength(leaked)
    assert error.value.code == "weak_password"
    assert "утеч" in str(error.value)


def test_check_password_strength_accepts_strong_password() -> None:
    portal.check_password_strength(PASSWORD)
    portal.check_password_strength("letters1")


async def test_register_account_rejects_leaked_password(db) -> None:
    with pytest.raises(portal.PortalError) as error:
        await portal.register_account(db, GUEST, "guest@example.com", "password1")
    assert error.value.code == "weak_password"


# --- Токены сессий ------------------------------------------------------------


async def test_sessions_store_digest_not_raw_token(db) -> None:
    token = await portal.create_session(db, OWNER, now=1000)
    async with db.execute("SELECT token FROM portal_sessions") as cur:
        rows = await cur.fetchall()

    assert len(rows) == 1
    stored = str(rows[0]["token"])
    assert stored != token
    assert len(stored) == 64
    assert all(ch in "0123456789abcdef" for ch in stored)
    assert stored == hashlib.sha256(token.encode("utf-8")).hexdigest()


async def test_resolve_session_finds_only_raw_token(db) -> None:
    token = await portal.create_session(db, OWNER, now=1000)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()

    session = await portal.resolve_session(db, token, now=1100)
    assert session is not None
    assert session["telegram_id"] == OWNER
    # Наружу отдаётся сырой токен: cookie и веб-слой работают как раньше.
    assert session["token"] == token
    # По дайджесту войти нельзя — иначе утечка БД давала бы доступ к панели.
    assert await portal.resolve_session(db, digest, now=1100) is None


async def test_destroy_session_works_only_by_raw_token(db) -> None:
    token = await portal.create_session(db, OWNER, now=1000)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()

    await portal.destroy_session(db, digest)
    assert await portal.resolve_session(db, token, now=1100) is not None

    await portal.destroy_session(db, token)
    assert await portal.resolve_session(db, token, now=1100) is None


async def test_select_org_works_only_by_raw_token(db) -> None:
    org = await portal.create_org(db, OWNER)
    token = await portal.create_session(db, OWNER, now=1000)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()

    await portal.select_org(db, digest, org["id"], OWNER)
    assert (await portal.resolve_session(db, token, now=1100))["active_org_id"] is None

    await portal.select_org(db, token, org["id"], OWNER)
    session = await portal.resolve_session(db, token, now=1100)
    assert session is not None and session["active_org_id"] == org["id"]


def test_session_ttl_has_single_source_of_truth() -> None:
    assert portal.SESSION_TTL == auth.SESSION_TTL_SECONDS
    assert auth.SESSION_TTL_SECONDS == 12 * 3600


async def test_session_lives_exactly_session_ttl(db) -> None:
    token = await portal.create_session(db, OWNER, now=5000)
    assert await portal.resolve_session(db, token, now=5000 + portal.SESSION_TTL - 1) is not None
    assert await portal.resolve_session(db, token, now=5000 + portal.SESSION_TTL) is None


def test_token_digest_matches_pg_backend() -> None:
    """Дайджест совпадает с эталоном ``app/db/pg/portal.py`` байт-в-байт."""
    pg_portal = pytest.importorskip("app.db.pg.portal", reason="PG-бэкенд требует asyncpg")
    for token in ("", "abc", "Zx9-_token_value", "токен"):
        expected = hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert portal._token_digest(token) == expected
        assert pg_portal._token_digest(token) == expected
