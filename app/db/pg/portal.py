"""PostgreSQL-бэкенд портала: аккаунты, организации, роли, коды и сессии.

Поведение обязано совпадать с эталоном ``app/services/portal.py`` (его и
оборачивает ``SqlitePortalStore``): те же коды ошибок ``PortalError``, те же
формы возвращаемых словарей, тот же явно переданный ``now`` (тесты
замораживают время, поэтому ``time.time()`` внутри запросов не вызывается).

Отличия от эталона только там, где их диктует конкурентность Postgres:

* погашение кода — один ``UPDATE ... RETURNING``: проверка «не использован» и
  запись происходят одной командой, поэтому два одновременных ``redeem``
  одного кода дают ровно один успех;
* лимит организаций — advisory-замок на владельца в транзакции плюс условный
  ``INSERT ... SELECT ... WHERE count < limit``, чтобы 11-я организация не
  появилась при гонке;
* токен сессии в БД не хранится: в колонку ``token`` пишется SHA-256 от него,
  наружу ``resolve_session`` отдаёт исходный токен, поэтому остальной код
  (``web/app.py``) разницы не видит.

Модуль не импортирует ``app/db/pg/__init__.py`` и ``app/db/pg/store.py``:
``app/db/pg`` — namespace-package, бандл собирает оркестратор.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from typing import Any

import asyncpg
from asyncpg.exceptions import UniqueViolationError

from app.db.contract.errors import Unavailable
from app.db.contract.models import now_ts
from app.services import portal as domain
from app.services.portal import (
    ALL_PERMS,
    CONNECT_CODE_TTL,
    INVITE_CODE_TTL,
    MAX_ORGS_PER_OWNER,
    PERM_CODES,
    PERM_MODERATE,
    PERM_SETTINGS,
    PRESET_ORDER,
    PRESETS,
    SESSION_TTL,
    PortalError,
)

__all__ = ["PgPortalStore"]

_ORG_LOCK_NAMESPACE = "shield:portal_orgs:"


# --- вспомогательное ----------------------------------------------------------


def _token_digest(token: str) -> str:
    """SHA-256 токена: в БД лежит хэш, сам токен знает только клиент."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_code() -> str:
    return secrets.token_hex(4).upper()


def _org_dict(row: asyncpg.Record) -> dict[str, Any]:
    """Строка ``portal_orgs`` -> словарь в форме эталона."""
    return {
        "id": int(row["id"]),
        "owner_telegram_id": int(row["owner_telegram_id"]),
        "name": row["name"],
        "created_at": int(row["created_at"]),
    }


def _org_limit_error() -> PortalError:
    return PortalError("org_limit", f"не больше {MAX_ORGS_PER_OWNER} организаций")


class PgPortalStore:
    """Портал поверх пула ``asyncpg``: те же вызовы, что у ``SqlitePortalStore``."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    # -- аккаунты ----------------------------------------------------------
    async def register_account(
        self, telegram_id: int, email: str, password: str, *, now: int | None = None
    ) -> None:
        telegram_id = domain.normalize_telegram_id(telegram_id)
        email = domain.normalize_email(email)
        domain.check_password_strength(password)
        # Argon2id — десятки миллисекунд; считаем в потоке,
        # чтобы не блокировать event loop.
        password_hash = await asyncio.to_thread(domain.hash_password, password)
        async with self.pool.acquire() as conn:
            # Предпроверки ради понятного кода (порядок как в SQLite-эталоне:
            # сначала telegram_id, потом email); уникальные индексы на
            # ``telegram_id`` и ``lower(email)`` остаются вторым рубежом против гонки.
            same_id = await conn.fetchval(
                "SELECT 1 FROM portal_accounts WHERE telegram_id = $1", telegram_id
            )
            if same_id is not None:
                raise PortalError("account_exists", "аккаунт уже зарегистрирован")
            taken = await conn.fetchval(
                "SELECT 1 FROM portal_accounts WHERE lower(email) = $1", email
            )
            if taken is not None:
                raise PortalError("email_exists", "этот email уже зарегистрирован")
            try:
                inserted = await conn.fetchval(
                    "INSERT INTO portal_accounts(telegram_id, email, password_hash, created_at) "
                    "VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (telegram_id) DO NOTHING "
                    "RETURNING telegram_id",
                    telegram_id,
                    email,
                    password_hash,
                    now_ts(now),
                )
            except UniqueViolationError as exc:
                raise PortalError("email_exists", "этот email уже зарегистрирован") from exc
        if inserted is None:
            raise PortalError("account_exists", "аккаунт уже зарегистрирован")

    async def get_account_email(self, telegram_id: int) -> str | None:
        """Email аккаунта (``None`` у старых аккаунтов без почты)."""
        telegram_id = domain.normalize_telegram_id(telegram_id)
        async with self.pool.acquire() as conn:
            email = await conn.fetchval(
                "SELECT email FROM portal_accounts WHERE telegram_id = $1", telegram_id
            )
        return None if email is None else str(email)

    async def _telegram_id_by_email(self, email: str) -> int | None:
        async with self.pool.acquire() as conn:
            found = await conn.fetchval(
                "SELECT telegram_id FROM portal_accounts WHERE lower(email) = $1", email
            )
        return None if found is None else int(found)

    async def authenticate(self, login: int | str, password: str) -> int:
        """Вход по Telegram ID или email: старые аккаунты входят по ID."""
        if isinstance(login, bool):
            raise PortalError("bad_credentials", "неверный id или пароль")
        text = str(login).strip()
        if text and domain.looks_like_email(text):
            telegram_id = await self._telegram_id_by_email(domain.normalize_email(text))
            if telegram_id is None:
                raise PortalError("bad_credentials", "неверный id или пароль")
        else:
            try:
                telegram_id = domain.normalize_telegram_id(text)
            except PortalError as exc:
                raise PortalError("bad_credentials", "неверный id или пароль") from exc
        async with self.pool.acquire() as conn:
            stored = await conn.fetchval(
                "SELECT password_hash FROM portal_accounts WHERE telegram_id = $1",
                telegram_id,
            )
        if stored is None:
            raise PortalError("bad_credentials", "неверный id или пароль")
        ok = await asyncio.to_thread(domain.verify_password, password, stored)
        if not ok:
            raise PortalError("bad_credentials", "неверный id или пароль")
        # Легаси-хэш (PBKDF2) перехэшируем на Argon2id при первом входе —
        # так же, как SQLite-реализация: иначе аккаунты, перенесённые миграцией,
        # навсегда остаются на старом формате.
        if await asyncio.to_thread(domain.password_needs_rehash, stored):
            fresh = await asyncio.to_thread(domain.hash_password, password)
            async with self.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE portal_accounts SET password_hash = $1 WHERE telegram_id = $2",
                    fresh,
                    telegram_id,
                )
        return telegram_id

    # -- организации -------------------------------------------------------
    async def create_org(
        self, owner_id: int, *, name: str | None = None, now: int | None = None
    ) -> dict[str, Any]:
        owner_id = domain.normalize_telegram_id(owner_id)
        timestamp = now_ts(now)
        async with self.pool.acquire() as conn, conn.transaction():
            # Advisory-замок на владельца: параллельные заявки одного человека
            # выстраиваются в очередь, поэтому подсчёт ниже не устаревает.
            # ``$2::bigint::text`` явно типизирует параметр: asyncpg не приводит
            # int к text сам (DataError), а склейка с текстовым неймспейсом
            # должна быть детерминированной.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1 || $2::bigint::text, 0))",
                _ORG_LOCK_NAMESPACE,
                owner_id,
            )
            count = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM portal_orgs WHERE owner_telegram_id = $1",
                    owner_id,
                )
                or 0
            )
            if count >= MAX_ORGS_PER_OWNER:
                raise _org_limit_error()
            clean_name = (name or "").strip() or f"Организация {count + 1}"
            # Лимит проверяется ещё и внутри INSERT: второй рубеж на случай,
            # если замок когда-нибудь снимут.
            org_id = await conn.fetchval(
                "INSERT INTO portal_orgs(owner_telegram_id, name, created_at) "
                "SELECT $1, $2, $3 "
                "WHERE (SELECT COUNT(*) FROM portal_orgs WHERE owner_telegram_id = $1) < $4 "
                "RETURNING id",
                owner_id,
                clean_name,
                timestamp,
                MAX_ORGS_PER_OWNER,
            )
            if org_id is None:
                raise _org_limit_error()
            await conn.execute(
                "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
                "VALUES ($1, $2, 'owner', $3) "
                "ON CONFLICT (org_id, telegram_id) DO NOTHING",
                org_id,
                owner_id,
                timestamp,
            )
            # Чаты, добавленные этим пользователем до создания организации,
            # привязываем к новой (как в эталоне).
            await conn.execute(
                "UPDATE chats SET org_id = $1 WHERE added_by = $2 AND org_id IS NULL",
                org_id,
                owner_id,
            )
            # ``org_id`` денормализован в events/warnings/punishments: у чатов,
            # писавших до создания организации, он NULL, и орг-скоуплённый
            # журнал/карантин/наказания были бы пусты. Заполняем историю.
            for table in ("events", "warnings", "punishments"):
                await conn.execute(
                    f"UPDATE {table} SET org_id = $1 "
                    "WHERE chat_id IN ("
                    "SELECT chat_id FROM chats WHERE added_by = $2 AND org_id = $1)",
                    org_id,
                    owner_id,
                )
            row = await conn.fetchrow(
                "SELECT id, owner_telegram_id, name, created_at FROM portal_orgs WHERE id = $1",
                org_id,
            )
        if row is None:  # pragma: no cover - строка только что вставлена
            raise PortalError("org_missing", "организация не найдена")
        return _org_dict(row)

    async def list_orgs(self, telegram_id: int) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT o.id, o.owner_telegram_id, o.name, o.created_at, m.role_key,
                       (SELECT COUNT(*) FROM chats c WHERE c.org_id = o.id) AS chats_total
                FROM portal_orgs o
                JOIN portal_members m ON m.org_id = o.id AND m.telegram_id = $1
                ORDER BY o.created_at, o.id
                """,
                int(telegram_id),
            )
        result: list[dict[str, Any]] = []
        for row in rows:
            org = _org_dict(row)
            org["role_key"] = row["role_key"]
            org["chats_total"] = int(row["chats_total"])
            org["is_owner"] = org["owner_telegram_id"] == int(telegram_id)
            result.append(org)
        return result

    async def get_org(self, org_id: int) -> dict[str, Any] | None:
        async with self.pool.acquire() as conn:
            return await self._get_org(conn, org_id)

    async def get_membership(self, org_id: int, telegram_id: int) -> str | None:
        async with self.pool.acquire() as conn:
            return await self._membership(conn, org_id, telegram_id)

    async def link_chat(self, chat_id: int, added_by: int, *, now: int | None = None) -> int | None:
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                org_id = await conn.fetchval(
                    "SELECT id FROM portal_orgs WHERE owner_telegram_id = $1 "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    int(added_by),
                )
                await conn.execute(
                    "UPDATE chats SET added_by = $1, org_id = COALESCE(org_id, $2) "
                    "WHERE chat_id = $3",
                    int(added_by),
                    org_id,
                    int(chat_id),
                )
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            raise Unavailable("не удалось привязать чат в PostgreSQL") from exc
        return int(org_id) if org_id is not None else None

    # -- роли и права ------------------------------------------------------
    async def list_roles(self, org_id: int) -> list[dict[str, Any]]:
        roles: list[dict[str, Any]] = [
            {
                "key": key,
                "name": PRESETS[key]["name"],
                "perms": list(PRESETS[key]["perms"]),
                "preset": True,
            }
            for key in PRESET_ORDER
        ]
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, name, perms FROM portal_roles WHERE org_id = $1 "
                "ORDER BY created_at, key",
                org_id,
            )
        for row in rows:
            roles.append(
                {
                    "key": row["key"],
                    "name": row["name"],
                    "perms": json.loads(row["perms"]),
                    "preset": False,
                }
            )
        return roles

    async def role_permissions(self, org_id: int, role_key: str) -> list[str]:
        async with self.pool.acquire() as conn:
            return await self._role_permissions(conn, org_id, role_key)

    async def member_permissions(self, org_id: int, telegram_id: int) -> list[str]:
        async with self.pool.acquire() as conn:
            return await self._member_permissions(conn, org_id, telegram_id)

    async def ensure_permission(self, org_id: int, telegram_id: int, perm: str) -> None:
        async with self.pool.acquire() as conn:
            perms = await self._member_permissions(conn, org_id, telegram_id)
        if perm not in perms:
            raise PortalError("forbidden", "недостаточно прав")

    async def create_role(
        self,
        org_id: int,
        telegram_id: int,
        key: str,
        name: str,
        perms: list[str],
        *,
        now: int | None = None,
    ) -> dict[str, Any]:
        clean_key = (key or "").strip().lower()
        clean_name = (name or "").strip() or clean_key
        allowed = [p for p in dict.fromkeys(perms) if p in ALL_PERMS]
        async with self.pool.acquire() as conn, conn.transaction():
            # Порядок проверок как в эталоне: сначала право, потом сам ключ.
            have = await self._member_permissions(conn, org_id, telegram_id)
            if PERM_SETTINGS not in have:
                raise PortalError("forbidden", "недостаточно прав")
            if not clean_key or not clean_key.replace("_", "").isalnum():
                raise PortalError("bad_role", "ключ роли: латиница, цифры, подчёркивания")
            if clean_key in PRESETS:
                raise PortalError("role_exists", "ключ совпадает с готовой ролью")
            if not allowed:
                raise PortalError("bad_role", "роль без прав")
            # Эскалация: одних ``settings`` мало для роли с moderate.
            if PERM_MODERATE in allowed and PERM_MODERATE not in have:
                raise PortalError("forbidden", "недостаточно прав")
            inserted = await conn.fetchval(
                "INSERT INTO portal_roles(org_id, key, name, perms, created_at) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (org_id, key) DO NOTHING "
                "RETURNING key",
                int(org_id),
                clean_key,
                clean_name,
                json.dumps(allowed),
                now_ts(now),
            )
        if inserted is None:
            raise PortalError("role_exists", "роль с таким ключом уже есть")
        return {"key": clean_key, "name": clean_name, "perms": allowed, "preset": False}

    # -- коды --------------------------------------------------------------
    async def create_connect_code(
        self,
        org_id: int,
        telegram_id: int,
        *,
        now: int | None = None,
        ttl: int = CONNECT_CODE_TTL,
    ) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            owner = await conn.fetchval(
                "SELECT owner_telegram_id FROM portal_orgs WHERE id = $1", org_id
            )
            if owner is None or int(owner) != int(telegram_id):
                raise PortalError("forbidden", "код подключения выдаёт владелец организации")
            return await self._insert_code(
                conn, org_id, "connect", "owner", int(telegram_id), ttl, now
            )

    async def create_invite_code(
        self,
        org_id: int,
        telegram_id: int,
        role_key: str,
        *,
        now: int | None = None,
        ttl: int = INVITE_CODE_TTL,
    ) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            have = await self._member_permissions(conn, org_id, telegram_id)
            if PERM_CODES not in have:
                raise PortalError("forbidden", "недостаточно прав")
            perms = await self._role_permissions(conn, org_id, role_key)
            if not perms:
                raise PortalError("role_missing", "роль не найдена")
            # Роль владельца выдаётся только адресным connect-кодом.
            if role_key == "owner":
                raise PortalError(
                    "forbidden", "роль владельца выдаётся кодом подключения, не приглашением"
                )
            # Приглашение не выдаёт право, которого нет у приглашающего.
            if PERM_MODERATE in perms and PERM_MODERATE not in have:
                raise PortalError("forbidden", "недостаточно прав")
            return await self._insert_code(conn, org_id, "invite", role_key, None, ttl, now)

    async def redeem_code(
        self, code: str, telegram_id: int, *, now: int | None = None
    ) -> dict[str, Any]:
        telegram_id = int(telegram_id)
        timestamp = now_ts(now)
        code_value = (code or "").strip().upper()
        async with self.pool.acquire() as conn, conn.transaction():
            # Одна команда на проверку и погашение: конкурентный redeem либо
            # ждёт на блокировке строки и видит used_at, либо не находит строку.
            row = await conn.fetchrow(
                "UPDATE portal_codes SET used_at = $2 "
                "WHERE code = $1 AND used_at IS NULL AND expires_at > $2 "
                "AND (kind <> 'connect' OR telegram_id IS NULL OR telegram_id = $3) "
                "RETURNING org_id, role_key, kind, created_at",
                code_value,
                timestamp,
                telegram_id,
            )
            if row is None:
                fresh = await conn.fetchrow(
                    "SELECT used_at, expires_at FROM portal_codes WHERE code = $1",
                    code_value,
                )
                raise self._redeem_error(fresh, timestamp)
            org_id = int(row["org_id"])
            role_key = str(row["role_key"])
            # Старые/новые инвайты на специальную роль владельца не погашаем
            # никогда (время выдачи не важно): привязка владельца идёт только
            # адресным connect-кодом с проверкой telegram_id. Транзакция откатит
            # used_at, код останется негашёным.
            if row["kind"] == "invite" and role_key.strip().lower() == "owner":
                raise PortalError(
                    "code_owner_invite",
                    "приглашение с ролью владельца отключено — используйте код подключения",
                )
            await conn.execute(
                "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (org_id, telegram_id) DO UPDATE SET role_key = excluded.role_key",
                org_id,
                telegram_id,
                role_key,
                timestamp,
            )
            org = await self._get_org(conn, org_id)
        if org is None:  # организация удалена вместе с кодом — FK не даст такого
            raise PortalError("code_invalid", "код не найден")
        return {"org": org, "role_key": role_key}

    # -- сессии ------------------------------------------------------------
    async def create_session(
        self,
        telegram_id: int,
        *,
        active_org_id: int | None = None,
        now: int | None = None,
    ) -> str:
        timestamp = now_ts(now)
        token = secrets.token_urlsafe(32)
        async with self.pool.acquire() as conn:
            # Вход — удобное место для уборки: read-write соединение уже есть.
            await self._purge_expired_sessions(conn, timestamp)
            await conn.execute(
                "INSERT INTO portal_sessions(token, telegram_id, active_org_id, "
                "created_at, expires_at) VALUES ($1, $2, $3, $4, $5)",
                _token_digest(token),
                int(telegram_id),
                active_org_id,
                timestamp,
                timestamp + SESSION_TTL,
            )
        return token

    async def resolve_session(self, token: str, *, now: int | None = None) -> dict[str, Any] | None:
        """Только чтение, как в эталоне: просрочку не удаляем (чистка в purge)."""
        if not token:
            return None
        timestamp = now_ts(now)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT telegram_id, active_org_id, expires_at FROM portal_sessions "
                "WHERE token = $1",
                _token_digest(token),
            )
        if row is None or int(row["expires_at"]) <= timestamp:
            return None
        return {
            "token": token,
            "telegram_id": int(row["telegram_id"]),
            "active_org_id": row["active_org_id"],
        }

    async def purge_expired_sessions(self, *, now: int | None = None) -> int:
        async with self.pool.acquire() as conn:
            return await self._purge_expired_sessions(conn, now_ts(now))

    async def destroy_session(self, token: str) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM portal_sessions WHERE token = $1", _token_digest(token))

    async def select_org(self, token: str, org_id: int, telegram_id: int) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            if await self._membership(conn, org_id, telegram_id) is None:
                raise PortalError("forbidden", "нет доступа к организации")
            await conn.execute(
                "UPDATE portal_sessions SET active_org_id = $1 WHERE token = $2",
                int(org_id),
                _token_digest(token),
            )

    async def members(self, org_id: int) -> list[dict[str, Any]]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT telegram_id, role_key, created_at FROM portal_members "
                "WHERE org_id = $1 ORDER BY created_at, telegram_id",
                int(org_id),
            )
        return [
            {
                "telegram_id": int(row["telegram_id"]),
                "role_key": row["role_key"],
                "created_at": int(row["created_at"]),
            }
            for row in rows
        ]

    # -- внутренние помощники (все принимают соединение) --------------------
    async def _get_org(self, conn: asyncpg.Connection, org_id: int) -> dict[str, Any] | None:
        row = await conn.fetchrow(
            "SELECT id, owner_telegram_id, name, created_at FROM portal_orgs WHERE id = $1",
            int(org_id),
        )
        return _org_dict(row) if row is not None else None

    async def _membership(
        self, conn: asyncpg.Connection, org_id: int, telegram_id: int
    ) -> str | None:
        role_key = await conn.fetchval(
            "SELECT role_key FROM portal_members WHERE org_id = $1 AND telegram_id = $2",
            int(org_id),
            int(telegram_id),
        )
        return str(role_key) if role_key is not None else None

    async def _role_permissions(
        self, conn: asyncpg.Connection, org_id: int, role_key: str
    ) -> list[str]:
        stored = await conn.fetchval(
            "SELECT perms FROM portal_roles WHERE org_id = $1 AND key = $2",
            int(org_id),
            role_key,
        )
        if stored is not None:
            return [str(p) for p in json.loads(stored)]
        preset = PRESETS.get(role_key)
        return list(preset["perms"]) if preset else []

    async def _member_permissions(
        self, conn: asyncpg.Connection, org_id: int, telegram_id: int
    ) -> list[str]:
        role_key = await self._membership(conn, org_id, telegram_id)
        if role_key is None:
            return []
        perms = await self._role_permissions(conn, org_id, role_key)
        # moderate даётся фактическому владельцу (portal_orgs.owner_telegram_id)
        # при проверке прав, а не пресету/роли: формальный member с
        # role_key=owner и пресет admin его не получают.
        owner = await conn.fetchval(
            "SELECT owner_telegram_id FROM portal_orgs WHERE id = $1", int(org_id)
        )
        if owner is not None and int(owner) == int(telegram_id) and PERM_MODERATE not in perms:
            perms.append(PERM_MODERATE)
        return perms

    async def _insert_code(
        self,
        conn: asyncpg.Connection,
        org_id: int,
        kind: str,
        role_key: str,
        telegram_id: int | None,
        ttl: int,
        now: int | None,
    ) -> dict[str, Any]:
        timestamp = now_ts(now)
        expires_at = timestamp + ttl
        # Код короткий (8 hex-символов), коллизия возможна: повторяем, а не
        # отдаём пользователю ошибку уникальности.
        for _ in range(5):
            code = _new_code()
            try:
                # Вложенная транзакция = SAVEPOINT: ловим конфликт, не теряя
                # внешнюю транзакцию (если она есть).
                async with conn.transaction():
                    await conn.execute(
                        "INSERT INTO portal_codes(code, org_id, kind, role_key, "
                        "telegram_id, created_at, expires_at) "
                        "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                        code,
                        int(org_id),
                        kind,
                        role_key,
                        telegram_id,
                        timestamp,
                        expires_at,
                    )
            except asyncpg.UniqueViolationError:
                continue
            return {
                "code": code,
                "org_id": int(org_id),
                "kind": kind,
                "role_key": role_key,
                "expires_at": expires_at,
                "ttl": ttl,
            }
        raise PortalError("code_collision", "не удалось создать уникальный код")

    async def _purge_expired_sessions(self, conn: asyncpg.Connection, timestamp: int) -> int:
        deleted = await conn.fetchval(
            "WITH gone AS (DELETE FROM portal_sessions WHERE expires_at <= $1 RETURNING 1) "
            "SELECT COUNT(*) FROM gone",
            timestamp,
        )
        return int(deleted or 0)

    @staticmethod
    def _redeem_error(row: asyncpg.Record | None, timestamp: int) -> PortalError:
        """Точный код ошибки по состоянию строки (порядок как в эталоне)."""
        if row is None:
            return PortalError("code_invalid", "код не найден")
        if row["used_at"] is not None:
            return PortalError("code_used", "код уже использован")
        if int(row["expires_at"]) <= timestamp:
            return PortalError("code_expired", "срок действия кода истёк")
        return PortalError("code_invalid", "код не подходит этому пользователю")
