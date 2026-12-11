"""Организации, веб-аккаунты и коды подключения «Щит-Контур».

Один модуль на двоих: его используют и бот (создание организации, выдача
кода в ЛС), и read-write API сайта (регистрация, вход, ввод кода, роли).
Ни aiogram, ни FastAPI здесь нет — только ``aiosqlite`` и стандартная
библиотека, поэтому логика тестируется на временной БД без сети.

Термины:
  * аккаунт — пара ``telegram_id`` + пароль; телеграм-id бот присылает в ЛС;
  * организация — набор чатов и участников; у владельца их до 10;
  * роль — набор прав (пресет из ``PRESETS`` или кастомная из БД);
  * код: ``connect`` (5 мин, владельцу для привязки аккаунта) или
    ``invite`` (вход в чужую панель с ролью).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from typing import Any

import aiosqlite

MAX_ORGS_PER_OWNER = 10
CONNECT_CODE_TTL = 5 * 60
INVITE_CODE_TTL = 7 * 24 * 60 * 60
SESSION_TTL = 30 * 24 * 60 * 60
MIN_PASSWORD_LENGTH = 8
PBKDF2_ITERATIONS = 120_000

# Права панели. Используются и пресетами, и кастомными ролями.
PERM_DASHBOARD = "dashboard"
PERM_JOURNAL = "journal"
PERM_QUARANTINE = "quarantine"
PERM_RULES = "rules"
PERM_USERS = "users"
PERM_GRAPH = "graph"
PERM_CHATS = "chats"
PERM_SETTINGS = "settings"
PERM_MEMBERS = "members"
PERM_CODES = "codes"

ALL_PERMS: tuple[str, ...] = (
    PERM_DASHBOARD,
    PERM_JOURNAL,
    PERM_QUARANTINE,
    PERM_RULES,
    PERM_USERS,
    PERM_GRAPH,
    PERM_CHATS,
    PERM_SETTINGS,
    PERM_MEMBERS,
    PERM_CODES,
)

# Готовые роли. ``key`` хранится в portal_members.role_key.
PRESETS: dict[str, dict[str, Any]] = {
    "owner": {"name": "Владелец", "perms": ALL_PERMS},
    "admin": {
        "name": "Администратор",
        "perms": (
            PERM_DASHBOARD,
            PERM_JOURNAL,
            PERM_QUARANTINE,
            PERM_RULES,
            PERM_USERS,
            PERM_GRAPH,
            PERM_CHATS,
            PERM_SETTINGS,
            PERM_MEMBERS,
            PERM_CODES,
        ),
    },
    "analyst": {
        "name": "Аналитик",
        "perms": (
            PERM_DASHBOARD,
            PERM_JOURNAL,
            PERM_RULES,
            PERM_USERS,
            PERM_GRAPH,
            PERM_CHATS,
        ),
    },
    "viewer": {
        "name": "Наблюдатель",
        "perms": (PERM_DASHBOARD, PERM_JOURNAL, PERM_CHATS),
    },
}

PRESET_ORDER = ("owner", "admin", "analyst", "viewer")


class PortalError(Exception):
    """Ошибка бизнес-правила с машинным кодом для API/бота."""

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(message or code)


def _now(now: int | None) -> int:
    return int(time.time()) if now is None else int(now)


# --- Пароли -------------------------------------------------------------------


def hash_password(password: str) -> str:
    """PBKDF2-SHA256 с солью; формат ``pbkdf2_sha256$iters$salt$hash``."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def check_password_strength(password: str) -> None:
    """Минимум 8 символов, хотя бы одна буква и одна цифра."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PortalError("weak_password", "пароль короче 8 символов")
    if not any(ch.isalpha() for ch in password):
        raise PortalError("weak_password", "в пароле нужна хотя бы одна буква")
    if not any(ch.isdigit() for ch in password):
        raise PortalError("weak_password", "в пароле нужна хотя бы одна цифра")


def normalize_telegram_id(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise PortalError("bad_telegram_id", "telegram_id должен быть числом") from exc
    if value <= 0:
        raise PortalError("bad_telegram_id", "telegram_id должен быть положительным")
    return value


# --- Аккаунты -----------------------------------------------------------------


async def register_account(
    conn: aiosqlite.Connection,
    telegram_id: int,
    password: str,
    *,
    now: int | None = None,
) -> None:
    telegram_id = normalize_telegram_id(telegram_id)
    check_password_strength(password)
    async with conn.execute(
        "SELECT 1 FROM portal_accounts WHERE telegram_id = ?", (telegram_id,)
    ) as cur:
        if await cur.fetchone() is not None:
            raise PortalError("account_exists", "аккаунт уже зарегистрирован")
    await conn.execute(
        "INSERT INTO portal_accounts(telegram_id, password_hash, created_at) VALUES (?, ?, ?)",
        (
            telegram_id,
            # PBKDF2 на 120k итераций — десятки миллисекунд; в event loop
            # это блокирует обработку всех остальных запросов.
            await asyncio.to_thread(hash_password, password),
            _now(now),
        ),
    )
    await conn.commit()


async def authenticate(conn: aiosqlite.Connection, telegram_id: int, password: str) -> int:
    telegram_id = normalize_telegram_id(telegram_id)
    async with conn.execute(
        "SELECT password_hash FROM portal_accounts WHERE telegram_id = ?", (telegram_id,)
    ) as cur:
        row = await cur.fetchone()
    if row is None or not await asyncio.to_thread(verify_password, password, row["password_hash"]):
        raise PortalError("bad_credentials", "неверный id или пароль")
    return telegram_id


# --- Организации --------------------------------------------------------------


def _org_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "owner_telegram_id": int(row["owner_telegram_id"]),
        "name": row["name"],
        "created_at": int(row["created_at"]),
    }


async def create_org(
    conn: aiosqlite.Connection,
    owner_id: int,
    name: str | None = None,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    owner_id = normalize_telegram_id(owner_id)
    async with conn.execute(
        "SELECT COUNT(*) AS n FROM portal_orgs WHERE owner_telegram_id = ?", (owner_id,)
    ) as cur:
        count = int((await cur.fetchone())["n"])
    if count >= MAX_ORGS_PER_OWNER:
        raise PortalError("org_limit", f"не больше {MAX_ORGS_PER_OWNER} организаций")
    timestamp = _now(now)
    clean_name = (name or "").strip() or f"Организация {count + 1}"
    # Лимит проверяется в том же INSERT: между SELECT COUNT и INSERT могла
    # пройти параллельная заявка, и владелец получал одиннадцатую организацию.
    cur = await conn.execute(
        "INSERT INTO portal_orgs(owner_telegram_id, name, created_at) "
        "SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM portal_orgs "
        "WHERE owner_telegram_id = ?) < ?",
        (owner_id, clean_name, timestamp, owner_id, MAX_ORGS_PER_OWNER),
    )
    if cur.rowcount != 1:
        await cur.close()
        await conn.rollback()
        raise PortalError("org_limit", f"не больше {MAX_ORGS_PER_OWNER} организаций")
    org_id = int(cur.lastrowid or 0)
    await cur.close()
    await conn.execute(
        "INSERT OR IGNORE INTO portal_members(org_id, telegram_id, role_key, created_at) "
        "VALUES (?, ?, 'owner', ?)",
        (org_id, owner_id, timestamp),
    )
    # Чаты, добавленные этим пользователем до создания организации, привязываем.
    await conn.execute(
        "UPDATE chats SET org_id = ? WHERE added_by = ? AND org_id IS NULL",
        (org_id, owner_id),
    )
    await conn.commit()
    async with conn.execute("SELECT * FROM portal_orgs WHERE id = ?", (org_id,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    return _org_dict(row)


async def list_orgs(conn: aiosqlite.Connection, telegram_id: int) -> list[dict[str, Any]]:
    async with conn.execute(
        """
        SELECT o.*, m.role_key,
               (SELECT COUNT(*) FROM chats c WHERE c.org_id = o.id) AS chats_total
        FROM portal_orgs o
        JOIN portal_members m ON m.org_id = o.id AND m.telegram_id = ?
        ORDER BY o.created_at, o.id
        """,
        (int(telegram_id),),
    ) as cur:
        rows = await cur.fetchall()
    result = []
    for row in rows:
        org = _org_dict(row)
        org["role_key"] = row["role_key"]
        org["chats_total"] = int(row["chats_total"])
        org["is_owner"] = org["owner_telegram_id"] == int(telegram_id)
        result.append(org)
    return result


async def get_org(conn: aiosqlite.Connection, org_id: int) -> dict[str, Any] | None:
    async with conn.execute("SELECT * FROM portal_orgs WHERE id = ?", (org_id,)) as cur:
        row = await cur.fetchone()
    return _org_dict(row) if row else None


async def get_membership(conn: aiosqlite.Connection, org_id: int, telegram_id: int) -> str | None:
    async with conn.execute(
        "SELECT role_key FROM portal_members WHERE org_id = ? AND telegram_id = ?",
        (org_id, int(telegram_id)),
    ) as cur:
        row = await cur.fetchone()
    return str(row["role_key"]) if row else None


async def link_chat(
    conn: aiosqlite.Connection, chat_id: int, added_by: int, *, now: int | None = None
) -> int | None:
    """Запомнить, кто добавил бота, и привязать чат к его последней организации."""
    async with conn.execute(
        "SELECT id FROM portal_orgs WHERE owner_telegram_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (int(added_by),),
    ) as cur:
        row = await cur.fetchone()
    org_id = int(row["id"]) if row else None
    await conn.execute(
        "UPDATE chats SET added_by = ?, org_id = COALESCE(org_id, ?) WHERE chat_id = ?",
        (int(added_by), org_id, int(chat_id)),
    )
    await conn.commit()
    return org_id


# --- Роли и права -------------------------------------------------------------


async def list_roles(conn: aiosqlite.Connection, org_id: int) -> list[dict[str, Any]]:
    roles = [
        {
            "key": key,
            "name": PRESETS[key]["name"],
            "perms": list(PRESETS[key]["perms"]),
            "preset": True,
        }
        for key in PRESET_ORDER
    ]
    async with conn.execute(
        "SELECT key, name, perms FROM portal_roles WHERE org_id = ? ORDER BY created_at, key",
        (org_id,),
    ) as cur:
        for row in await cur.fetchall():
            roles.append(
                {
                    "key": row["key"],
                    "name": row["name"],
                    "perms": json.loads(row["perms"]),
                    "preset": False,
                }
            )
    return roles


async def role_permissions(conn: aiosqlite.Connection, org_id: int, role_key: str) -> list[str]:
    async with conn.execute(
        "SELECT perms FROM portal_roles WHERE org_id = ? AND key = ?", (org_id, role_key)
    ) as cur:
        row = await cur.fetchone()
    if row is not None:
        return [str(p) for p in json.loads(row["perms"])]
    preset = PRESETS.get(role_key)
    return list(preset["perms"]) if preset else []


async def member_permissions(
    conn: aiosqlite.Connection, org_id: int, telegram_id: int
) -> list[str]:
    role_key = await get_membership(conn, org_id, telegram_id)
    if role_key is None:
        return []
    return await role_permissions(conn, org_id, role_key)


async def ensure_permission(
    conn: aiosqlite.Connection, org_id: int, telegram_id: int, perm: str
) -> None:
    perms = await member_permissions(conn, org_id, telegram_id)
    if perm not in perms:
        raise PortalError("forbidden", "недостаточно прав")


async def create_role(
    conn: aiosqlite.Connection,
    org_id: int,
    telegram_id: int,
    key: str,
    name: str,
    perms: list[str],
    *,
    now: int | None = None,
) -> dict[str, Any]:
    await ensure_permission(conn, org_id, telegram_id, PERM_SETTINGS)
    clean_key = (key or "").strip().lower()
    if not clean_key or not clean_key.replace("_", "").isalnum():
        raise PortalError("bad_role", "ключ роли: латиница, цифры, подчёркивания")
    if clean_key in PRESETS:
        raise PortalError("role_exists", "ключ совпадает с готовой ролью")
    allowed = [p for p in dict.fromkeys(perms) if p in ALL_PERMS]
    if not allowed:
        raise PortalError("bad_role", "роль без прав")
    async with conn.execute(
        "SELECT 1 FROM portal_roles WHERE org_id = ? AND key = ?", (org_id, clean_key)
    ) as cur:
        if await cur.fetchone() is not None:
            raise PortalError("role_exists", "роль с таким ключом уже есть")
    await conn.execute(
        "INSERT INTO portal_roles(org_id, key, name, perms, created_at) VALUES (?, ?, ?, ?, ?)",
        (org_id, clean_key, name.strip() or clean_key, json.dumps(allowed), _now(now)),
    )
    await conn.commit()
    return {"key": clean_key, "name": name.strip() or clean_key, "perms": allowed, "preset": False}


# --- Коды ---------------------------------------------------------------------


def _new_code() -> str:
    return secrets.token_hex(4).upper()


async def _insert_code(
    conn: aiosqlite.Connection,
    org_id: int,
    kind: str,
    role_key: str,
    telegram_id: int | None,
    ttl: int,
    now: int | None,
) -> dict[str, Any]:
    timestamp = _now(now)
    expires_at = timestamp + ttl
    # Код короткий (8 hex-символов), совпадение возможно; повторяем, а не
    # отдаём пользователю ошибку IntegrityError из-за коллизии.
    for _ in range(5):
        code = _new_code()
        try:
            await conn.execute(
                "INSERT INTO portal_codes(code, org_id, kind, role_key, telegram_id, "
                "created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (code, org_id, kind, role_key, telegram_id, timestamp, expires_at),
            )
        except sqlite3.IntegrityError:
            continue
        await conn.commit()
        return {
            "code": code,
            "org_id": org_id,
            "kind": kind,
            "role_key": role_key,
            "expires_at": expires_at,
            "ttl": ttl,
        }
    raise PortalError("code_collision", "не удалось создать уникальный код")


async def create_connect_code(
    conn: aiosqlite.Connection,
    org_id: int,
    telegram_id: int,
    *,
    now: int | None = None,
    ttl: int = CONNECT_CODE_TTL,
) -> dict[str, Any]:
    org = await get_org(conn, org_id)
    if org is None or org["owner_telegram_id"] != int(telegram_id):
        raise PortalError("forbidden", "код подключения выдаёт владелец организации")
    return await _insert_code(conn, org_id, "connect", "owner", int(telegram_id), ttl, now)


async def create_invite_code(
    conn: aiosqlite.Connection,
    org_id: int,
    telegram_id: int,
    role_key: str,
    *,
    now: int | None = None,
    ttl: int = INVITE_CODE_TTL,
) -> dict[str, Any]:
    await ensure_permission(conn, org_id, telegram_id, PERM_CODES)
    perms = await role_permissions(conn, org_id, role_key)
    if not perms:
        raise PortalError("role_missing", "роль не найдена")
    return await _insert_code(conn, org_id, "invite", role_key, None, ttl, now)


async def redeem_code(
    conn: aiosqlite.Connection,
    code: str,
    telegram_id: int,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Погасить код и добавить аккаунт в организацию. Возвращает организацию+роль."""
    telegram_id = int(telegram_id)
    timestamp = _now(now)
    code_value = (code or "").strip().upper()
    async with conn.execute("SELECT * FROM portal_codes WHERE code = ?", (code_value,)) as cur:
        row = await cur.fetchone()
    if row is None:
        raise PortalError("code_invalid", "код не найден")
    if row["used_at"] is not None:
        raise PortalError("code_used", "код уже использован")
    if int(row["expires_at"]) <= timestamp:
        raise PortalError("code_expired", "срок действия кода истёк")
    if row["kind"] == "connect" and row["telegram_id"] not in (None, telegram_id):
        raise PortalError("code_invalid", "код выдан другому пользователю")

    role_key = str(row["role_key"])
    org_id = int(row["org_id"])
    # Погашение атомарное: проверка «не использован» и запись — один UPDATE.
    # Раньше два запроса подряд могли оба пройти проверку, и код срабатывал
    # дважды (или падал IntegrityError при одновременном вводе).
    cur = await conn.execute(
        "UPDATE portal_codes SET used_at = ? WHERE code = ? AND used_at IS NULL "
        "AND expires_at > ? AND (kind <> 'connect' OR telegram_id IS NULL "
        "OR telegram_id = ?)",
        (timestamp, row["code"], timestamp, telegram_id),
    )
    if cur.rowcount != 1:
        await cur.close()
        await conn.rollback()
        async with conn.execute(
            "SELECT used_at, expires_at FROM portal_codes WHERE code = ?", (row["code"],)
        ) as check:
            fresh = await check.fetchone()
        if fresh is not None and fresh["used_at"] is not None:
            raise PortalError("code_used", "код уже использован")
        if fresh is not None and int(fresh["expires_at"]) <= timestamp:
            raise PortalError("code_expired", "срок действия кода истёк")
        raise PortalError("code_invalid", "код не подходит этому пользователю")
    await cur.close()
    await conn.execute(
        "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(org_id, telegram_id) DO UPDATE SET role_key = excluded.role_key",
        (org_id, telegram_id, role_key, timestamp),
    )
    await conn.commit()
    org = await get_org(conn, org_id)
    assert org is not None
    return {"org": org, "role_key": role_key}


# --- Сессии -------------------------------------------------------------------


async def create_session(
    conn: aiosqlite.Connection,
    telegram_id: int,
    *,
    active_org_id: int | None = None,
    now: int | None = None,
) -> str:
    timestamp = _now(now)
    # Заодно чистим просроченные сессии: вход — единственное место, где
    # наверняка есть read-write соединение.
    await purge_expired_sessions(conn, now=timestamp)
    token = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO portal_sessions(token, telegram_id, active_org_id, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (token, int(telegram_id), active_org_id, timestamp, timestamp + SESSION_TTL),
    )
    await conn.commit()
    return token


async def resolve_session(
    conn: aiosqlite.Connection, token: str, *, now: int | None = None
) -> dict[str, Any] | None:
    """Прочитать сессию. Только чтение: соединение может быть read-only.

    Просроченная сессия не удаляется здесь — DELETE на ``query_only``
    соединении давал 503 вместо аккуратного «не авторизован».
    Чистка — в ``purge_expired_sessions`` на read-write соединении.
    """
    if not token:
        return None
    timestamp = _now(now)
    async with conn.execute("SELECT * FROM portal_sessions WHERE token = ?", (token,)) as cur:
        row = await cur.fetchone()
    if row is None or int(row["expires_at"]) <= timestamp:
        return None
    return {
        "token": row["token"],
        "telegram_id": int(row["telegram_id"]),
        "active_org_id": row["active_org_id"],
    }


async def purge_expired_sessions(conn: aiosqlite.Connection, *, now: int | None = None) -> int:
    """Удалить просроченные сессии; возвращает, сколько удалено."""
    cur = await conn.execute("DELETE FROM portal_sessions WHERE expires_at <= ?", (_now(now),))
    deleted = int(cur.rowcount or 0)
    await cur.close()
    await conn.commit()
    return deleted


async def destroy_session(conn: aiosqlite.Connection, token: str) -> None:
    await conn.execute("DELETE FROM portal_sessions WHERE token = ?", (token,))
    await conn.commit()


async def select_org(conn: aiosqlite.Connection, token: str, org_id: int, telegram_id: int) -> None:
    if await get_membership(conn, org_id, telegram_id) is None:
        raise PortalError("forbidden", "нет доступа к организации")
    await conn.execute(
        "UPDATE portal_sessions SET active_org_id = ? WHERE token = ?", (org_id, token)
    )
    await conn.commit()


async def members(conn: aiosqlite.Connection, org_id: int) -> list[dict[str, Any]]:
    async with conn.execute(
        "SELECT telegram_id, role_key, created_at FROM portal_members "
        "WHERE org_id = ? ORDER BY created_at, telegram_id",
        (org_id,),
    ) as cur:
        return [dict(row) for row in await cur.fetchall()]
