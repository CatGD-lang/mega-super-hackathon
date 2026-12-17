"""Организации, веб-аккаунты и коды подключения Phylax Chat Manager.

Один модуль на двоих: его используют и бот (создание организации, выдача
кода в ЛС), и read-write API сайта (регистрация, вход, ввод кода, роли).
Ни aiogram, ни FastAPI здесь нет — только ``aiosqlite``, стандартная
библиотека и ``app.services.auth`` (Argon2id, хэш токена, TTL сессии),
поэтому логика тестируется на временной БД без сети.

Пароли хранятся в Argon2id (старый PBKDF2-формат читается и перехэшируется
при входе), в ``portal_sessions.token`` лежит SHA-256 от токена сессии —
так же, как в эталонном ``app/db/pg/portal.py``.

Термины:
  * аккаунт — ``telegram_id`` + обязательный email + пароль; телеграм-id бот
    присылает в ЛС, вход на сайт — по ID или по email;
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
import re
import secrets
import sqlite3
import time
from typing import Any

import aiosqlite

from app.services import auth

MAX_ORGS_PER_OWNER = 10
MAX_ORG_NAME = 120
# Части имени Telegram: ограничение колонки и разумный запас для UI.
MAX_PROFILE_PART = 64
CONNECT_CODE_TTL = 5 * 60
INVITE_CODE_TTL = 7 * 24 * 60 * 60
# TTL сессии — один источник истины: ``app.services.auth``. Раньше здесь было
# 30 суток против 12 часов у ``auth``, и вход на сайт жил дольше, чем бот
# считал сессию актуальной. Константа остаётся публичной: её читает
# ``web/app.py`` в ``max_age`` cookie.
SESSION_TTL = auth.SESSION_TTL_SECONDS
MIN_PASSWORD_LENGTH = auth.MIN_PASSWORD_LENGTH
# Итерации старого PBKDF2-формата: нужны только для проверки уже
# сохранённых хэшей, новый пароль считается Argon2id.
PBKDF2_ITERATIONS = 120_000
_LEGACY_PREFIX = "pbkdf2_sha256$"

# Права панели. Используются и пресетами, и кастомными ролями.
PERM_DASHBOARD = "dashboard"
PERM_JOURNAL = "journal"
PERM_QUARANTINE = "quarantine"
# Отдельное явное право на ИСПОЛНЕНИЕ действий через сайт (удаление,
# предупреждение, бан и т.п.). ``PERM_QUARANTINE`` остаётся только чтением
# очереди ручной проверки: наблюдать карантин — не то же самое, что действовать.
PERM_MODERATE = "moderate"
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
    PERM_MODERATE,
    PERM_RULES,
    PERM_USERS,
    PERM_GRAPH,
    PERM_CHATS,
    PERM_SETTINGS,
    PERM_MEMBERS,
    PERM_CODES,
)

# Пресеты панели НЕ выдают moderate автоматически: право исполнения действий
# получает только фактический владелец (portal_orgs.owner_telegram_id) при
# проверке прав, остальные — лишь через явную кастомную роль с moderate.
# Формальный member с role_key=owner (или admin) права moderate не получает.
PRESET_PERMS: tuple[str, ...] = tuple(p for p in ALL_PERMS if p != PERM_MODERATE)

# Готовые роли. ``key`` хранится в portal_members.role_key.
PRESETS: dict[str, dict[str, Any]] = {
    "owner": {"name": "Владелец", "perms": PRESET_PERMS},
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
#
# Хэширование живёт в ``app.services.auth``: Argon2id с параметрами из констант
# модуля. Здесь остаются обёртки в прежних именах (их зовут ``web/app.py``,
# ``app/db/pg/portal.py`` и бот) плюс проверка старых PBKDF2-хэшей.


def hash_password(password: str) -> str:
    """Argon2id-хэш пароля; соль и параметры — внутри строки ``$argon2id$...``."""
    return auth.hash_password(password)


def verify_password(password: str, stored: str) -> bool:
    """Проверить пароль по Argon2id- или старому PBKDF2-хэшу.

    Возвращает ``bool`` (не ``VerifyResult``): по этому значению принимают
    решение ``authenticate`` и ``app/db/pg/portal.py``.
    """
    if not isinstance(stored, str) or not stored:
        return False
    if stored.startswith(_LEGACY_PREFIX):
        return _verify_legacy_password(password, stored)
    return auth.verify_password(password, stored).ok


def password_needs_rehash(stored: str) -> bool:
    """True, если хэш устарел и его надо пересчитать при входе.

    Старый PBKDF2-формат считается устаревшим всегда; для Argon2id решает
    ``auth.needs_rehash`` (сменились ``m``/``t``/``p``). Битый хэш — False.
    """
    if not isinstance(stored, str) or not stored:
        return False
    if stored.startswith(_LEGACY_PREFIX):
        return True
    return auth.needs_rehash(stored)


def _verify_legacy_password(password: str, stored: str) -> bool:
    """Проверка PBKDF2-хэша прежнего формата ``pbkdf2_sha256$iters$salt$hash``."""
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
    """Требования к паролю из ``auth.password_strength``.

    Минимум 8 символов и запрет паролей из списка утечек — раньше здесь
    проверялись только длина и состав, поэтому ``12345678`` проходил.
    """
    ok, reason = auth.password_strength(password)
    if not ok:
        raise PortalError("weak_password", reason)


def normalize_telegram_id(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise PortalError("bad_telegram_id", "telegram_id должен быть числом") from exc
    if value <= 0:
        raise PortalError("bad_telegram_id", "telegram_id должен быть положительным")
    return value


# Почта — второй идентификатор входа. Ограничения намеренно консервативные:
# одна «собака», непустые части, точка в домене и вменяемая длина. Полную
# проверку RFC 5322 не делаем — доставляемость всё равно проверяется письмом,
# а формат нужен лишь чтобы отсечь опечатки вроде «user@».
MAX_EMAIL_LENGTH = 254
MAX_EMAIL_LOCAL = 64
_EMAIL_LOCAL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$"
)
_EMAIL_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)


def normalize_email(raw: Any) -> str:
    """Привести email к каноническому виду: trim + нижний регистр.

    Хранится и сравнивается только каноническая форма, поэтому
    ``User@Example.COM `` и ``user@example.com`` — один аккаунт. Неверный
    формат — ``PortalError("bad_email")``: API отдаёт 400.
    """
    value = raw.strip().lower() if isinstance(raw, str) else ""
    if not value:
        raise PortalError("bad_email", "укажите email")
    if len(value) > MAX_EMAIL_LENGTH:
        raise PortalError("bad_email", "слишком длинный email")
    local, _, domain = value.rpartition("@")
    if not local or not domain:
        raise PortalError("bad_email", "email должен быть вида name@example.com")
    if len(local) > MAX_EMAIL_LOCAL or not _EMAIL_LOCAL_RE.fullmatch(local):
        raise PortalError("bad_email", "некорректный email")
    if not _EMAIL_DOMAIN_RE.fullmatch(domain) or ".." in value:
        raise PortalError("bad_email", "некорректный домен email")
    return value


def looks_like_email(raw: str) -> bool:
    """Похоже ли поле входа на email (есть ``@``), а не на Telegram ID."""
    return "@" in raw


def login_identifier(login: Any = None, telegram_id: Any = None, email: Any = None) -> Any:
    """Выбрать единственный идентификатор входа из полей запроса.

    Новый клиент шлёт ``login`` (одно поле «Telegram ID или email»), старый —
    ``telegram_id``, некоторые — ``email``. Приоритет: ``login`` -> ``telegram_id``
    -> ``email``; пустые значения пропускаются. Ничего не выбрано — ``bad_login``
    (400): это ошибка запроса, а не неверные учётные данные.
    """
    for candidate in (login, telegram_id, email):
        if candidate is None or isinstance(candidate, bool):
            continue
        if isinstance(candidate, str) and not candidate.strip():
            continue
        return candidate.strip() if isinstance(candidate, str) else candidate
    raise PortalError("bad_login", "укажите Telegram ID или email")



# --- Аккаунты -----------------------------------------------------------------


async def register_account(
    conn: aiosqlite.Connection,
    telegram_id: int,
    email: str,
    password: str,
    *,
    now: int | None = None,
) -> None:
    telegram_id = normalize_telegram_id(telegram_id)
    email = normalize_email(email)
    check_password_strength(password)
    async with conn.execute(
        "SELECT 1 FROM portal_accounts WHERE platform = 'telegram' AND telegram_id = ? "
        "UNION ALL SELECT 1 FROM portal_identity_links WHERE platform = 'telegram' AND user_id = ?",
        (telegram_id, telegram_id),
    ) as cur:
        if await cur.fetchone() is not None:
            raise PortalError("account_exists", "аккаунт уже зарегистрирован")
    # Проверка до вставки — чтобы отдать понятный код; уникальный индекс
    # на таблице остаётся вторым рубежом против гонки двух регистраций.
    async with conn.execute(
        "SELECT 1 FROM portal_accounts WHERE email = ?", (email,)
    ) as cur:
        if await cur.fetchone() is not None:
            raise PortalError("email_exists", "этот email уже зарегистрирован")
    try:
        await conn.execute(
            "INSERT INTO portal_accounts(platform, telegram_id, email, password_hash, created_at) "
            "VALUES ('telegram', ?, ?, ?, ?)",
            (
                telegram_id,
                email,
                # Argon2id намеренно «дорогой» (64 МиБ, 3 прохода): десятки
                # миллисекунд в event loop заблокировали бы остальные запросы.
                await asyncio.to_thread(hash_password, password),
                _now(now),
            ),
        )
    except sqlite3.IntegrityError as exc:
        await conn.rollback()
        if str(exc) == "portal identity already linked":
            raise PortalError("account_exists", "аккаунт уже зарегистрирован") from exc
        raise PortalError("email_exists", "этот email уже зарегистрирован") from exc
    await conn.commit()


def _platform(platform: str) -> str:
    if platform not in ("telegram", "vk"):
        raise PortalError("bad_platform", "неизвестная платформа")
    return platform


def _principal_id(raw: Any, platform: str) -> int:
    user_id = normalize_telegram_id(raw)
    if platform == "vk" and user_id >= 2_000_000_000:
        raise PortalError("bad_login", "ожидается VK ID пользователя")
    return user_id


async def account_telegram_id_by_email(
    conn: aiosqlite.Connection, email: str, *, platform: str = "telegram",
) -> int | None:
    """Provider ID по нормализованному email в указанной платформе."""
    async with conn.execute(
        "SELECT telegram_id FROM portal_accounts WHERE platform = ? AND email = ?",
        (_platform(platform), email),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None else int(row["telegram_id"])


async def get_account_email(
    conn: aiosqlite.Connection, telegram_id: int, *, platform: str = "telegram",
) -> str | None:
    """Email аккаунта (``None`` у старых аккаунтов, созданных до почты)."""
    async with conn.execute(
        "SELECT email FROM portal_accounts WHERE platform = ? AND telegram_id = ?",
        (_platform(platform), telegram_id),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None or row["email"] is None else str(row["email"])


async def resolve_login(
    conn: aiosqlite.Connection, login: Any, *, platform: str = "telegram",
) -> int:
    """Provider ID по строке входа: числа — как ID, с ``@`` — как email.

    Старые аккаунты без почты входят по ID и работают без изменений.
    Неверная строка/неизвестный аккаунт — ``bad_credentials`` (401): форма
    ответа не подсказывает, что именно не подошло.
    """
    platform = _platform(platform)
    try:
        if isinstance(login, bool):
            raise ValueError
        if isinstance(login, int):
            return _principal_id(login, platform)
        text = str(login).strip()
        if not text:
            raise ValueError
        if looks_like_email(text):
            found = await account_telegram_id_by_email(
                conn, normalize_email(text), platform=platform,
            )
            if found is None:
                raise PortalError("bad_credentials", "неверный id или пароль")
            return found
        return _principal_id(int(text), platform)
    except (PortalError, TypeError, ValueError) as exc:
        if isinstance(exc, PortalError) and exc.code == "bad_credentials":
            raise
        raise PortalError("bad_credentials", "неверный id или пароль") from exc


async def authenticate(
    conn: aiosqlite.Connection, login: Any, password: str, *, platform: str = "telegram",
) -> int:
    """Проверить пароль и вернуть provider ID (по умолчанию Telegram).

    ``login`` — Telegram ID (int или строка из цифр) либо email. Старый
    вызов ``authenticate(conn, 123, pw)`` и вход ``"user@example.com"``
    проходят через одно и то же разрешение идентификатора.
    """
    telegram_id = await resolve_login(conn, login, platform=platform)
    async with conn.execute(
        "SELECT password_hash FROM portal_accounts WHERE platform = ? AND telegram_id = ?",
        (platform, telegram_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise PortalError("bad_credentials", "неверный id или пароль")
    stored = str(row["password_hash"])
    if not await asyncio.to_thread(verify_password, password, stored):
        raise PortalError("bad_credentials", "неверный id или пароль")
    # Перехэширование при входе: только здесь пароль есть в открытом виде.
    # Старый PBKDF2-хэш (или Argon2 с устаревшими параметрами) заменяется на
    # актуальный Argon2id — постепенная миграция без сброса паролей.
    if await asyncio.to_thread(password_needs_rehash, stored):
        fresh = await asyncio.to_thread(hash_password, password)
        await conn.execute(
            "UPDATE portal_accounts SET password_hash = ? "
            "WHERE platform = ? AND telegram_id = ? AND password_hash = ?",
            (fresh, platform, telegram_id, stored),
        )
        await conn.commit()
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
    platform: str = "telegram",
) -> dict[str, Any]:
    platform = _platform(platform)
    owner_id = _principal_id(owner_id, platform)
    async with conn.execute(
        "SELECT COUNT(*) AS n FROM portal_orgs "
        "WHERE owner_platform = ? AND owner_telegram_id = ?",
        (platform, owner_id),
    ) as cur:
        count = int((await cur.fetchone())["n"])
    if count >= MAX_ORGS_PER_OWNER:
        raise PortalError("org_limit", f"не больше {MAX_ORGS_PER_OWNER} организаций")
    timestamp = _now(now)
    clean_name = (name or "").strip() or f"Организация {count + 1}"
    # Лимит проверяется в том же INSERT: между SELECT COUNT и INSERT могла
    # пройти параллельная заявка, и владелец получал одиннадцатую организацию.
    cur = await conn.execute(
        "INSERT INTO portal_orgs(owner_platform, owner_telegram_id, name, created_at) "
        "SELECT ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM portal_orgs "
        "WHERE owner_platform = ? AND owner_telegram_id = ?) < ?",
        (platform, owner_id, clean_name, timestamp, platform, owner_id, MAX_ORGS_PER_OWNER),
    )
    if cur.rowcount != 1:
        await cur.close()
        await conn.rollback()
        raise PortalError("org_limit", f"не больше {MAX_ORGS_PER_OWNER} организаций")
    org_id = int(cur.lastrowid or 0)
    await cur.close()
    await conn.execute(
        "INSERT OR IGNORE INTO portal_members(org_id, platform, telegram_id, role_key, created_at) "
        "VALUES (?, ?, ?, 'owner', ?)",
        (org_id, platform, owner_id, timestamp),
    )
    # Чаты, добавленные этим пользователем до создания организации, привязываем.
    await conn.execute(
        "UPDATE chats SET org_id = ? WHERE platform = ? "
        "AND added_by = ? AND org_id IS NULL "
        "AND (? = 'telegram' OR (peer_kind = 'conversation' AND bot_id > 0))",
        (org_id, platform, owner_id, platform),
    )
    await conn.commit()
    async with conn.execute("SELECT * FROM portal_orgs WHERE id = ?", (org_id,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    return _org_dict(row)


async def list_orgs(
    conn: aiosqlite.Connection, telegram_id: int, *, platform: str = "telegram",
) -> list[dict[str, Any]]:
    async with conn.execute(
        """
        SELECT o.*, m.role_key,
               (SELECT COUNT(*) FROM chats c WHERE c.org_id = o.id) AS chats_total
        FROM portal_orgs o
        JOIN portal_members m ON m.org_id = o.id AND m.platform = ? AND m.telegram_id = ?
        ORDER BY o.created_at, o.id
        """,
        (_platform(platform), int(telegram_id)),
    ) as cur:
        rows = await cur.fetchall()
    result = []
    for row in rows:
        org = _org_dict(row)
        org["role_key"] = row["role_key"]
        org["chats_total"] = int(row["chats_total"])
        org["is_owner"] = (
            row["owner_platform"] == platform and org["owner_telegram_id"] == int(telegram_id)
        )
        if platform == "vk":
            org["owner_platform"] = row["owner_platform"]
        result.append(org)
    return result


async def get_org(conn: aiosqlite.Connection, org_id: int) -> dict[str, Any] | None:
    async with conn.execute("SELECT * FROM portal_orgs WHERE id = ?", (org_id,)) as cur:
        row = await cur.fetchone()
    return _org_dict(row) if row else None


def _clean_org_name(name: str | None) -> str:
    """Проверить новое название организации (переименование, не создание)."""
    clean = (name or "").strip()
    if not clean:
        raise PortalError("bad_name", "название организации не может быть пустым")
    if len(clean) > MAX_ORG_NAME:
        raise PortalError("bad_name", f"название не длиннее {MAX_ORG_NAME} символов")
    return clean


async def rename_org(
    conn: aiosqlite.Connection,
    org_id: int,
    telegram_id: int,
    name: str | None,
    *,
    now: int | None = None,
    platform: str = "telegram",
) -> dict[str, Any]:
    """Переименовать организацию: владелец или обладатель права ``settings``.

    Проверка идёт по ``org_id`` из пути и ``telegram_id`` сессии, поэтому чужой
    тенант получает ``forbidden``: ``ensure_permission`` не находит членство.
    """
    await ensure_permission(conn, org_id, telegram_id, PERM_SETTINGS, platform=platform)
    clean = _clean_org_name(name)
    await conn.execute(
        "UPDATE portal_orgs SET name = ? WHERE id = ?",
        (clean, int(org_id)),
    )
    await conn.commit()
    org = await get_org(conn, org_id)
    if org is None:  # pragma: no cover - строка существует, раз право сработало
        raise PortalError("org_missing", "организация не найдена")
    return org


# --- Профиль аккаунта ---------------------------------------------------------
#
# Имя приходит только из доверенного Telegram update (``User.first_name`` /
# ``User.last_name``): веб-форма не может его подставить. Если строки нет,
# ``get_profile`` берёт последнее известное ``seen_users.full_name`` — это
# тоже запись из Telegram, а не произвольная подпись.


def _clean_name_part(value: str | None) -> str:
    return (value or "").strip()[:MAX_PROFILE_PART]


async def touch_profile(
    conn: aiosqlite.Connection,
    telegram_id: int,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Сохранить имя из Telegram update и вернуть актуальный профиль."""
    telegram_id = normalize_telegram_id(telegram_id)
    first = _clean_name_part(first_name)
    last = _clean_name_part(last_name)
    if not first and not last:
        raise PortalError("bad_name", "пустое имя профиля")
    await conn.execute(
        """
        INSERT INTO portal_profiles(platform, telegram_id, first_name, last_name, updated_at)
        VALUES ('telegram', ?, ?, ?, ?)
        ON CONFLICT(platform, telegram_id) DO UPDATE SET
            first_name = excluded.first_name,
            last_name  = excluded.last_name,
            updated_at = excluded.updated_at
        """,
        (telegram_id, first, last, _now(now)),
    )
    await conn.commit()
    return {
        "telegram_id": telegram_id,
        "first_name": first,
        "last_name": last,
        "display_name": " ".join(part for part in (first, last) if part),
    }


async def get_profile(
    conn: aiosqlite.Connection, telegram_id: int, *, platform: str = "telegram",
) -> dict[str, Any] | None:
    """Имя для верхней панели или ``None`` (тогда фронт покажет «Аккаунт»)."""
    telegram_id = int(telegram_id)
    async with conn.execute(
        "SELECT first_name, last_name FROM portal_profiles "
        "WHERE platform = ? AND telegram_id = ?",
        (_platform(platform), telegram_id),
    ) as cur:
        row = await cur.fetchone()
    display = ""
    if row is not None:
        display = " ".join(
            part for part in (row["first_name"], row["last_name"]) if part
        ).strip()
    if not display and platform == "vk":
        return None  # No fallback to profiles observed in unrelated VK chats.
    if not display:
        # Фолбэк для аккаунтов, у которых ещё не было /start после релиза:
        # последняя запись имени из Telegram в любом чате.
        async with conn.execute(
            "SELECT full_name FROM seen_users "
            "WHERE platform = 'telegram' AND user_id = ? AND full_name <> '' "
            "ORDER BY last_seen DESC LIMIT 1",
            (telegram_id,),
        ) as cur:
            fallback = await cur.fetchone()
        if fallback is None:
            return None
        display = str(fallback["full_name"]).strip()
        if not display:
            return None
        return {
            "telegram_id": telegram_id,
            "first_name": "",
            "last_name": "",
            "display_name": display,
        }
    return {
        "telegram_id": telegram_id,
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "display_name": display,
    }


async def get_membership(
    conn: aiosqlite.Connection, org_id: int, telegram_id: int, *, platform: str = "telegram",
) -> str | None:
    async with conn.execute(
        "SELECT role_key FROM portal_members WHERE platform = ? "
        "AND org_id = ? AND telegram_id = ?",
        (_platform(platform), org_id, int(telegram_id)),
    ) as cur:
        row = await cur.fetchone()
    return str(row["role_key"]) if row else None


async def link_chat(
    conn: aiosqlite.Connection, chat_id: int, added_by: int, *, now: int | None = None
) -> int | None:
    """Запомнить, кто добавил бота, и привязать чат к его последней организации."""
    async with conn.execute(
        "SELECT id FROM portal_orgs WHERE owner_platform = 'telegram' AND owner_telegram_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (int(added_by),),
    ) as cur:
        row = await cur.fetchone()
    org_id = int(row["id"]) if row else None
    await conn.execute(
        "UPDATE chats SET added_by = ?, org_id = COALESCE(org_id, ?) "
        "WHERE platform = 'telegram' AND chat_id = ?",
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
    conn: aiosqlite.Connection, org_id: int, telegram_id: int, *, platform: str = "telegram",
) -> list[str]:
    role_key = await get_membership(conn, org_id, telegram_id, platform=platform)
    if role_key is None:
        return []
    perms = await role_permissions(conn, org_id, role_key)
    # moderate даётся фактическому владельцу организации при проверке прав, а не
    # пресету/роли: формальный member с role_key=owner им не наделяется. Так
    # право не наследуется старыми ролями и не «протекает» через пресеты.
    async with conn.execute(
        "SELECT 1 FROM portal_orgs WHERE id=? AND owner_platform=? AND owner_telegram_id=?",
        (org_id, platform, int(telegram_id)),
    ) as cur:
        if PERM_MODERATE not in perms and await cur.fetchone() is not None:
            perms.append(PERM_MODERATE)
    return perms


async def ensure_permission(
    conn: aiosqlite.Connection, org_id: int, telegram_id: int, perm: str, *,
    platform: str = "telegram",
) -> None:
    perms = await member_permissions(conn, org_id, telegram_id, platform=platform)
    if perm not in perms:
        raise PortalError("forbidden", "недостаточно прав")


async def ensure_moderate_permission(
    conn: aiosqlite.Connection, org_id: int, telegram_id: int, *, platform: str = "telegram",
) -> None:
    """Проверить право исполнять действия через сайт.

    Отдельная точка входа для write-эндпоинтов сайта (удалить, предупредить,
    забанить): они обязаны требовать ``PERM_MODERATE``, а не ``PERM_QUARANTINE``
    — карантин доступен только для чтения. Право добавляется при проверке
    только фактическому владельцу (``portal_orgs.owner_telegram_id``), поэтому
    формальный member с ``role_key=owner`` и пресет admin его не получают;
    кастомная роль без явного ``moderate`` получает ``forbidden``.
    """
    await ensure_permission(conn, org_id, telegram_id, PERM_MODERATE, platform=platform)


async def create_role(
    conn: aiosqlite.Connection,
    org_id: int,
    telegram_id: int,
    key: str,
    name: str,
    perms: list[str],
    *,
    now: int | None = None,
    platform: str = "telegram",
) -> dict[str, Any]:
    await ensure_permission(conn, org_id, telegram_id, PERM_SETTINGS, platform=platform)
    clean_key = (key or "").strip().lower()
    if not clean_key or not clean_key.replace("_", "").isalnum():
        raise PortalError("bad_role", "ключ роли: латиница, цифры, подчёркивания")
    if clean_key in PRESETS:
        raise PortalError("role_exists", "ключ совпадает с готовой ролью")
    allowed = [p for p in dict.fromkeys(perms) if p in ALL_PERMS]
    if not allowed:
        raise PortalError("bad_role", "роль без прав")
    # Эскалация: ``settings`` сам по себе не даёт создать роль с правом
    # исполнения действий — moderate выдаёт только тот, у кого оно есть.
    if PERM_MODERATE in allowed:
        await ensure_moderate_permission(conn, org_id, telegram_id, platform=platform)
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
                "INSERT INTO portal_codes(code, org_id, platform, kind, role_key, telegram_id, "
                "created_at, expires_at) VALUES (?, ?, 'telegram', ?, ?, ?, ?, ?)",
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
    async with conn.execute(
        "SELECT 1 FROM portal_orgs WHERE id = ? AND owner_platform = 'telegram' "
        "AND owner_telegram_id = ?",
        (org_id, int(telegram_id)),
    ) as cur:
        if await cur.fetchone() is None:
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
    platform: str = "telegram",
) -> dict[str, Any]:
    await ensure_permission(conn, org_id, telegram_id, PERM_CODES, platform=platform)
    perms = await role_permissions(conn, org_id, role_key)
    if not perms:
        raise PortalError("role_missing", "роль не найдена")
    # Приглашение не выдаёт право, которого нет у приглашающего: одного
    # ``codes`` мало, чтобы позвать в admin/owner или роль с moderate.
    if PERM_MODERATE in perms:
        await ensure_moderate_permission(conn, org_id, telegram_id, platform=platform)
    # Роль владельца выдаётся только адресным connect-кодом (с проверкой
    # привязки telegram_id), а не приглашением.
    if role_key == "owner":
        raise PortalError("forbidden", "роль владельца выдаётся кодом подключения, не приглашением")
    return await _insert_code(conn, org_id, "invite", role_key, None, ttl, now)


async def redeem_code(
    conn: aiosqlite.Connection,
    code: str,
    telegram_id: int,
    *,
    now: int | None = None,
    platform: str = "telegram",
) -> dict[str, Any]:
    """Погасить код и добавить аккаунт в организацию. Возвращает организацию+роль."""
    telegram_id = int(telegram_id)
    platform = _platform(platform)
    if platform == "vk":
        return await _redeem_vk(conn, code, telegram_id, now=now)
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
    if row["kind"] == "connect" and (
        row["platform"] != "telegram" or row["telegram_id"] != telegram_id
    ):
        raise PortalError("code_invalid", "код выдан другому пользователю")

    role_key = str(row["role_key"])
    org_id = int(row["org_id"])
    # Уже выписанные приглашения на роль владельца не погашаем никогда (время
    # выдачи не важно): адресная привязка — только через connect-код. Код не
    # гасим, чтобы его судьбу решал оркестратор/владелец, а не тихий redeem.
    if row["kind"] == "invite" and str(row["role_key"]).strip().lower() == "owner":
        raise PortalError(
            "code_owner_invite",
            "приглашение с ролью владельца отключено — используйте код подключения",
        )
    # Погашение атомарное: проверка «не использован» и запись — один UPDATE.
    # Раньше два запроса подряд могли оба пройти проверку, и код срабатывал
    # дважды (или падал IntegrityError при одновременном вводе).
    cur = await conn.execute(
        "UPDATE portal_codes SET used_at = ? WHERE code = ? AND used_at IS NULL "
        "AND expires_at > ? AND (kind <> 'connect' OR (platform = 'telegram' AND telegram_id = ?))",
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
        "INSERT INTO portal_members(org_id, platform, telegram_id, role_key, created_at) "
        "VALUES (?, 'telegram', ?, ?, ?) "
        "ON CONFLICT(org_id, platform, telegram_id) DO UPDATE SET role_key = excluded.role_key",
        (org_id, telegram_id, role_key, timestamp),
    )
    await conn.commit()
    org = await get_org(conn, org_id)
    assert org is not None
    return {"org": org, "role_key": role_key}


async def _consume_vk_code(
    conn: aiosqlite.Connection, code: str, user_id: int, now: int, *, connect_only: bool,
) -> tuple[int, str]:
    """Consume an eligible code while holding the caller's SQLite write transaction."""
    value = (code or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F]{8}", value):
        raise PortalError("code_invalid", "код не подходит этому пользователю")
    async with conn.execute(
        "SELECT c.*, o.owner_platform, o.owner_telegram_id FROM portal_codes c "
        "JOIN portal_orgs o ON o.id=c.org_id WHERE c.code=?", (value,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise PortalError("code_invalid", "код не подходит этому пользователю")
    role = str(row["role_key"])
    is_owner = row["owner_platform"] == "vk" and row["owner_telegram_id"] == user_id
    if row["kind"] == "connect":
        if not (row["platform"] == "vk" and row["telegram_id"] == user_id
                and is_owner and role == "owner"):
            raise PortalError("code_invalid", "код не подходит этому пользователю")
    elif row["kind"] != "invite" or connect_only:
        raise PortalError("code_invalid", "код не подходит этому пользователю")
    elif role.strip().lower() == "owner":
        raise PortalError("code_owner_invite", "приглашение с ролью владельца отключено")
    if row["used_at"] is not None:
        raise PortalError("code_used", "код уже использован")
    if int(row["expires_at"]) <= now:
        raise PortalError("code_expired", "срок действия кода истёк")
    org_id = int(row["org_id"])
    if row["kind"] == "invite" and not await role_permissions(conn, org_id, role):
        raise PortalError("role_missing", "роль не найдена")
    if is_owner:
        role = "owner"  # A generic invite cannot replace the actual owner's membership.
    await conn.execute("UPDATE portal_codes SET used_at=? WHERE code=?", (now, value))
    await conn.execute(
        "INSERT INTO portal_members(org_id,platform,telegram_id,role_key,created_at) "
        "VALUES (?,'vk',?,?,?) ON CONFLICT(org_id,platform,telegram_id) "
        "DO UPDATE SET role_key=excluded.role_key", (org_id, user_id, role, now),
    )
    return org_id, role


async def _redeem_vk(
    conn: aiosqlite.Connection, code: str, user_id: int, *, now: int | None,
) -> dict[str, Any]:
    user_id = _principal_id(user_id, "vk")
    await conn.execute("BEGIN IMMEDIATE")
    try:
        async with conn.execute(
            "SELECT 1 FROM portal_accounts WHERE platform='vk' AND telegram_id=? "
            "UNION ALL SELECT 1 FROM portal_identity_links WHERE platform='vk' AND user_id=?",
            (user_id, user_id),
        ) as cur:
            if await cur.fetchone() is None:
                raise PortalError("forbidden", "нет VK-аккаунта")
        org_id, role = await _consume_vk_code(conn, code, user_id, _now(now), connect_only=False)
        org = await get_org(conn, org_id)
        assert org is not None
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return {"org": org, "role_key": role}


# --- Сессии -------------------------------------------------------------------


def _token_digest(token: str) -> str:
    """SHA-256 (hex) токена сессии: в БД лежит только дайджест.

    Совпадает байт-в-байт с ``app/db/pg/portal.py:57-59`` (hex sha256 от
    utf-8), поэтому ``scripts/migrate_to_pg.py`` переносит ``portal_sessions``
    как есть, а сессия, созданная на SQLite, читается на PostgreSQL.
    Наружу (в cookie) по-прежнему уходит сырой токен: дайджест не даёт войти.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def register_vk_account(
    conn: aiosqlite.Connection, user_id: int, email: str, password: str, code: str, *,
    now: int | None = None,
) -> str:
    """Verify the addressed DM code, register and issue a session in one commit."""
    user_id = _principal_id(user_id, "vk")
    email = normalize_email(email)
    check_password_strength(password)
    password_hash = await asyncio.to_thread(hash_password, password)
    await conn.execute("BEGIN IMMEDIATE")
    try:
        timestamp = _now(now)
        async with conn.execute(
            "SELECT 1 FROM portal_accounts WHERE platform='vk' AND telegram_id=? "
            "UNION ALL SELECT 1 FROM portal_identity_links WHERE platform='vk' AND user_id=?",
            (user_id, user_id),
        ) as cur:
            if await cur.fetchone() is not None:
                raise PortalError("account_exists", "аккаунт уже зарегистрирован")
        org_id, _ = await _consume_vk_code(conn, code, user_id, timestamp, connect_only=True)
        async with conn.execute(
            "INSERT INTO portal_accounts(platform,telegram_id,email,password_hash,created_at) "
            "VALUES ('vk',?,?,?,?) ON CONFLICT(lower(email)) DO NOTHING",
            (user_id, email, password_hash, timestamp),
        ) as cur:
            if cur.rowcount != 1:
                raise PortalError("email_exists", "этот email уже зарегистрирован")
        token = await _insert_session(conn, "vk", user_id, org_id, timestamp)
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    return token


async def create_session(
    conn: aiosqlite.Connection,
    telegram_id: int,
    *,
    active_org_id: int | None = None,
    now: int | None = None,
    platform: str = "telegram",
) -> str:
    platform = _platform(platform)
    token = await _insert_session(conn, platform, int(telegram_id), active_org_id, _now(now))
    await conn.commit()
    return token


async def _insert_session(
    conn: aiosqlite.Connection, platform: str, user_id: int, org_id: int | None, now: int,
) -> str:
    await _delete_expired_sessions(conn, now)
    token = secrets.token_urlsafe(32)
    await conn.execute(
        "INSERT INTO portal_sessions(token, platform, telegram_id, active_org_id, created_at, "
        "expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (_token_digest(token), platform, user_id, org_id, now, now + SESSION_TTL),
    )
    return token


async def resolve_session(
    conn: aiosqlite.Connection, token: str, *, now: int | None = None,
    platform: str | None = "telegram",
) -> dict[str, Any] | None:
    """Прочитать сессию. Только чтение: соединение может быть read-only.

    Просроченная сессия не удаляется здесь — DELETE на ``query_only``
    соединении давал 503 вместо аккуратного «не авторизован».
    Чистка — в ``purge_expired_sessions`` на read-write соединении.
    """
    if not token:
        return None
    timestamp = _now(now)
    # Only a trusted consumer may opt into both platforms; the cookie determines scope.
    digest = _token_digest(token)
    query = ("SELECT platform, telegram_id, active_org_id, expires_at "
             "FROM portal_sessions WHERE token=?")
    params = (digest,)
    if platform is not None:
        query += " AND platform=?"
        params = (digest, _platform(platform))
    async with conn.execute(query, params) as cur:
        row = await cur.fetchone()
    if row is None or int(row["expires_at"]) <= timestamp:
        return None
    # Наружу отдаём исходный (сырой) токен: по нему ``web/app.py`` вызывает
    # ``select_org``/``destroy_session``, как и в PG-бэкенде.
    result = {
        "token": token,
        "telegram_id": int(row["telegram_id"]),
        "active_org_id": row["active_org_id"],
    }
    if platform != "telegram":
        result["platform"] = row["platform"]
    return result


async def purge_expired_sessions(conn: aiosqlite.Connection, *, now: int | None = None) -> int:
    """Удалить просроченные сессии; возвращает, сколько удалено."""
    deleted = await _delete_expired_sessions(conn, _now(now))
    await conn.commit()
    return deleted


async def _delete_expired_sessions(conn: aiosqlite.Connection, now: int) -> int:
    async with conn.execute("DELETE FROM portal_sessions WHERE expires_at<=?", (now,)) as cur:
        return int(cur.rowcount or 0)


async def destroy_session(
    conn: aiosqlite.Connection, token: str, *, platform: str | None = "telegram",
) -> None:
    digest = _token_digest(token)
    if platform is None:
        await conn.execute("DELETE FROM portal_sessions WHERE token=?", (digest,))
    else:
        await conn.execute("DELETE FROM portal_sessions WHERE platform=? AND token=?",
                           (_platform(platform), digest))
    await conn.commit()


async def select_org(
    conn: aiosqlite.Connection, token: str, org_id: int, telegram_id: int, *,
    platform: str = "telegram", now: int | None = None,
) -> None:
    if platform == "telegram":
        if await get_membership(conn, org_id, telegram_id) is None:
            raise PortalError("forbidden", "нет доступа к организации")
        await conn.execute(
            "UPDATE portal_sessions SET active_org_id=? "
            "WHERE platform='telegram' AND token=? AND telegram_id=?",
            (org_id, _token_digest(token), int(telegram_id)),
        )
        await conn.commit()
        return
    async with conn.execute(
        "UPDATE portal_sessions SET active_org_id = ? "
        "WHERE platform=? AND token=? AND telegram_id=? AND expires_at>? "
        "AND EXISTS (SELECT 1 FROM portal_members m WHERE m.platform=portal_sessions.platform "
        "AND m.telegram_id=portal_sessions.telegram_id AND m.org_id=?)",
        (org_id, _platform(platform), _token_digest(token), int(telegram_id), _now(now), org_id),
    ) as cur:
        changed = cur.rowcount
    if changed != 1:
        await conn.rollback()
        raise PortalError("forbidden", "нет доступа к организации")
    await conn.commit()


async def members(
    conn: aiosqlite.Connection, org_id: int, *, include_platform: bool = False,
) -> list[dict[str, Any]]:
    async with conn.execute(
        """
        SELECT m.platform, m.telegram_id, m.role_key, m.created_at,
               COALESCE(NULLIF(TRIM(COALESCE(p.first_name, '') || ' ' ||
                                    COALESCE(p.last_name, '')), ''),
                   (SELECT TRIM(u.full_name) FROM seen_users u
                     JOIN chats c ON c.platform = u.platform AND c.chat_id = u.chat_id
                                 AND c.org_id = m.org_id
                     WHERE u.platform = m.platform AND u.user_id = m.telegram_id
                         AND TRIM(u.full_name) <> ''
                    ORDER BY u.last_seen DESC, u.chat_id LIMIT 1)) AS display_name
        FROM portal_members m
        LEFT JOIN portal_profiles p ON p.platform = m.platform AND p.telegram_id = m.telegram_id
        WHERE m.org_id = ? AND (? OR m.platform = 'telegram')
        ORDER BY m.created_at, m.telegram_id, m.platform
        """,
        (org_id, include_platform),
    ) as cur:
        result = [dict(row) for row in await cur.fetchall()]
    if not include_platform:
        for row in result:
            del row["platform"]
    return result
