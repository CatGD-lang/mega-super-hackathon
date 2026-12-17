"""A second, bot-verified login ID for one existing SQLite portal account."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import aiosqlite

from app.services import portal

BUTTON_TEXT = "Привязать к аккаунту сайта"
CALLBACK = "portal:link-identity"
TTL = 300
_COOLDOWN = 10
_CODE_BYTES = 8


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def issue_in_transaction(
    conn: sqlite3.Connection, platform: str, user_id: int, now: int,
) -> str | None:
    """Return plaintext to the calling DM handler only. Never persist it in an outbox."""
    platform = portal._platform(platform)
    user_id = portal._principal_id(user_id, platform)
    conn.execute("DELETE FROM portal_identity_codes WHERE expires_at <= ?", (now,))
    code = secrets.token_hex(_CODE_BYTES).upper()
    row = conn.execute(
        """INSERT INTO portal_identity_codes(platform,user_id,digest,created_at,expires_at)
           VALUES (?,?,?,?,?) ON CONFLICT(platform,user_id) DO UPDATE
           SET digest=excluded.digest, created_at=excluded.created_at,
               expires_at=excluded.expires_at
           WHERE portal_identity_codes.created_at <= ? RETURNING 1""",
        (platform, user_id, _digest(code), now, now + TTL, now - _COOLDOWN),
    ).fetchone()
    return code if row else None


async def issue_telegram(path: Path, user_id: int) -> str | None:
    def issue() -> str | None:
        with closing(sqlite3.connect(path, timeout=5)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            return issue_in_transaction(conn, "telegram", user_id, int(time.time()))

    return await asyncio.to_thread(issue)


def dm_text(code: str, user_id: int) -> str:
    return (
        f"Код привязки аккаунта: {code}\nВаш ID: {user_id}\n\n"
        "Действует 5 минут и только один раз. Введите его в разделе «Способы входа» "
        "кабинета, к которому хотите привязать этот профиль. Никому не пересылайте код."
    )


async def account_for_alias(
    conn: aiosqlite.Connection, platform: str, user_id: int,
) -> tuple[str, int] | None:
    async with conn.execute(
        "SELECT account_platform, account_id FROM portal_identity_links "
        "WHERE platform=? AND user_id=?",
        (platform, user_id),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None else (str(row[0]), int(row[1]))


async def identities(conn: aiosqlite.Connection, platform: str, user_id: int) -> dict[str, str]:
    async with conn.execute(
        "SELECT platform, user_id FROM portal_identity_links "
        "WHERE account_platform=? AND account_id=?",
        (platform, user_id),
    ) as cur:
        row = await cur.fetchone()
    return {platform: str(user_id), **({str(row[0]): str(row[1])} if row else {})}


async def _password_hash(conn: aiosqlite.Connection, platform: str, user_id: int) -> str | None:
    async with conn.execute(
        "SELECT password_hash FROM portal_accounts WHERE platform=? AND telegram_id=?",
        (platform, user_id),
    ) as cur:
        row = await cur.fetchone()
    return str(row[0]) if row else None


async def link(
    conn: aiosqlite.Connection, token: str, target_platform: str, raw_id: int | str,
    raw_code: str, password: str, *, now: int | None = None,
) -> dict[str, str]:
    target_platform = portal._platform(target_platform)
    value = str(raw_id).strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise portal.PortalError("bad_id", "некорректный ID пользователя")
    target_id = portal._principal_id(value, target_platform)
    if target_id >= 2**63:
        raise portal.PortalError("bad_id", "некорректный ID пользователя")
    code = raw_code.strip().upper()
    bad_code = portal.PortalError("bad_link_code", "код привязки неверен или истёк")
    if len(code) != _CODE_BYTES * 2 or any(c not in "0123456789ABCDEF" for c in code):
        raise bad_code
    session = await portal.resolve_session(conn, token, platform=None, now=now)
    if session is None:
        raise portal.PortalError("session_expired", "войдите в кабинет заново")
    platform, user_id = session["platform"], session["telegram_id"]
    if platform == target_platform:
        raise portal.PortalError("identity_conflict", "эта платформа уже подключена к кабинету")
    stored = await _password_hash(conn, platform, user_id)
    if stored is None or not await asyncio.to_thread(portal.verify_password, password, stored):
        raise portal.PortalError("bad_credentials", "неверный пароль кабинета")

    await conn.execute("BEGIN IMMEDIATE")
    try:
        timestamp = portal._now(now)
        fresh = await portal.resolve_session(conn, token, platform=None, now=timestamp)
        if fresh is None or (fresh["platform"], fresh["telegram_id"]) != (platform, user_id):
            raise portal.PortalError("session_expired", "войдите в кабинет заново")
        if await _password_hash(conn, platform, user_id) != stored:
            raise portal.PortalError("bad_credentials", "неверный пароль кабинета")
        async with conn.execute(
            "DELETE FROM portal_identity_codes WHERE platform=? AND user_id=? AND digest=? "
            "AND expires_at>? RETURNING 1",
            (target_platform, target_id, _digest(code), timestamp),
        ) as cur:
            if await cur.fetchone() is None:
                raise bad_code
        try:
            await conn.execute(
                "INSERT INTO portal_identity_links VALUES (?,?,?,?,?)",
                (target_platform, target_id, platform, user_id, timestamp),
            )
        except sqlite3.IntegrityError as exc:
            raise portal.PortalError(
                "identity_conflict",
                "этот профиль уже зарегистрирован или одна из платформ уже привязана; "
                "два кабинета не объединяются",
            ) from exc
        result = await identities(conn, platform, user_id)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return result
