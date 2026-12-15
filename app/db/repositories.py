"""Репозитории: чаты, фильтры, белый список, варны, события, настройки."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import aiosqlite

# DTO живут в контракте (общие для SQLite и PostgreSQL) и реэкспортируются
# отсюда, чтобы старые импорты `from app.db.repositories import Chat` работали.
from app.db.contract.models import (  # noqa: F401
    Chat,
    ChatFilter,
    ChatRole,
    Event,
    PendingDelete,
    PunishmentRecord,
    SeenUser,
    Warning,
    WhitelistEntry,
)
from app.db.schema import CHAT_FILTERS_CRUD, IMMUNITIES_CRUD, SQLITE, Crud, quote
from app.services.staff import StaffRepository


def _now(now: int | None) -> int:
    return int(time.time()) if now is None else int(now)


class ChatRepository:
    FIELDS = frozenset(
        {
            "title",
            "enabled",
            "mode",
            "review_threshold",
            "block_threshold",
            "max_warnings",
            "mute_duration",
            "ban_duration",
            "log_channel_id",
            "first_message_action",
            "edit_policy",
            "limit_action",
            "limit_duration",
        }
    )

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int) -> Chat | None:
        async with self.conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,)) as cur:
            row = await cur.fetchone()
        return Chat.from_row(row) if row else None

    async def get_or_create(
        self,
        chat_id: int,
        *,
        title: str | None = None,
        now: int | None = None,
    ) -> Chat:
        timestamp = _now(now)
        await self.conn.execute(
            """
            INSERT INTO chats(chat_id, title, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = COALESCE(excluded.title, chats.title),
                updated_at = excluded.updated_at
            """,
            (chat_id, title, timestamp, timestamp),
        )
        await self.conn.commit()
        chat = await self.get(chat_id)
        assert chat is not None
        return chat

    async def update(self, chat_id: int, *, now: int | None = None, **fields: Any) -> Chat | None:
        unknown = set(fields) - self.FIELDS
        if unknown:
            raise ValueError(f"неизвестные поля чата: {sorted(unknown)}")
        if not fields:
            return await self.get(chat_id)

        if "enabled" in fields:
            fields["enabled"] = int(bool(fields["enabled"]))

        fields["updated_at"] = _now(now)
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = [*fields.values(), chat_id]
        async with self.conn.execute(
            f"UPDATE chats SET {assignments} WHERE chat_id = ?", values
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return await self.get(chat_id) if changed else None

    async def list_enabled(self) -> list[Chat]:
        async with self.conn.execute(
            "SELECT * FROM chats WHERE enabled = 1 ORDER BY chat_id"
        ) as cur:
            rows = await cur.fetchall()
        return [Chat.from_row(row) for row in rows]


class FilterRepository:
    _CRUD = Crud(CHAT_FILTERS_CRUD, dialect=SQLITE)

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def upsert(
        self,
        chat_id: int,
        detector: str,
        *,
        enabled: bool = True,
        weight: float = 1.0,
        threshold: int | None = None,
        options: dict[str, Any] | None = None,
    ) -> ChatFilter:
        if options is not None and not isinstance(options, dict):
            raise TypeError("options должен быть словарём")
        await self._CRUD.upsert(
            self.conn,
            {
                "chat_id": chat_id,
                "detector": detector,
                "enabled": enabled,
                "weight": weight,
                "threshold": threshold,
                "options_json": options or {},
            },
        )
        await self.conn.commit()
        result = await self.get(chat_id, detector)
        assert result is not None
        return result

    async def get(self, chat_id: int, detector: str) -> ChatFilter | None:
        statement = self._CRUD.get_sql({"chat_id": chat_id, "detector": detector})
        # JSON оставляем текстом: его разбирает общий DTO, как и на PG.
        async with self.conn.execute(statement.sql, statement.params) as cur:
            row = await cur.fetchone()
        return ChatFilter.from_row(row) if row else None

    async def list(self, chat_id: int) -> list[ChatFilter]:
        async with self.conn.execute(
            f"SELECT {self._CRUD.select_columns} FROM {quote(self._CRUD.table.name)}"
            " WHERE chat_id = ? ORDER BY detector",
            (chat_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [ChatFilter.from_row(row) for row in rows]

    async def delete(self, chat_id: int, detector: str) -> bool:
        deleted = await self._CRUD.delete(self.conn, {"chat_id": chat_id, "detector": detector})
        await self.conn.commit()
        return deleted


class WhitelistRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def add(
        self,
        chat_id: int,
        user_id: int,
        *,
        added_by: int | None = None,
        reason: str = "",
        now: int | None = None,
    ) -> bool:
        async with self.conn.execute(
            """
            INSERT OR IGNORE INTO whitelist(chat_id, user_id, added_by, reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, added_by, reason, _now(now)),
        ) as cur:
            added = cur.rowcount
        await self.conn.commit()
        return bool(added)

    async def remove(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM whitelist WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)

    async def is_whitelisted(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM whitelist WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def list(self, chat_id: int) -> list[WhitelistEntry]:
        async with self.conn.execute(
            "SELECT * FROM whitelist WHERE chat_id = ? ORDER BY user_id",
            (chat_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [WhitelistEntry.from_row(row) for row in rows]


class WarningRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def add(
        self,
        chat_id: int,
        user_id: int,
        *,
        moderator_id: int | None = None,
        rule_id: str | None = None,
        reason: str = "",
        ttl_seconds: int | None = None,
        now: int | None = None,
    ) -> int:
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ValueError("ttl_seconds должен быть положительным")
        timestamp = _now(now)
        expires_at = None if ttl_seconds is None else timestamp + ttl_seconds
        async with self.conn.execute(
            """
            INSERT INTO warnings(chat_id, user_id, moderator_id, rule_id, reason,
                                 created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, moderator_id, rule_id, reason, timestamp, expires_at),
        ) as cur:
            warning_id = cur.lastrowid
        await self.conn.commit()
        assert warning_id is not None
        return warning_id

    async def count_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int:
        async with self.conn.execute(
            """
            SELECT COUNT(*) FROM warnings
            WHERE chat_id = ? AND user_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (chat_id, user_id, _now(now)),
        ) as cur:
            row = await cur.fetchone()
        return int(row[0])

    async def list_active(
        self,
        chat_id: int,
        user_id: int,
        *,
        now: int | None = None,
        limit: int = 50,
    ) -> list[Warning]:
        async with self.conn.execute(
            """
            SELECT * FROM warnings
            WHERE chat_id = ? AND user_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (chat_id, user_id, _now(now), _limit(limit)),
        ) as cur:
            rows = await cur.fetchall()
        return [Warning.from_row(row) for row in rows]

    async def revoke(self, warning_id: int, *, now: int | None = None) -> bool:
        async with self.conn.execute(
            "UPDATE warnings SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (_now(now), warning_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def revoke_all_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int:
        """Обнулить счётчик: отозвать все действующие варны (история остаётся)."""
        timestamp = _now(now)
        async with self.conn.execute(
            """
            UPDATE warnings SET revoked_at = ?
            WHERE chat_id = ? AND user_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (timestamp, chat_id, user_id, timestamp),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return int(changed)

    async def purge_expired(self, *, now: int | None = None) -> int:
        async with self.conn.execute(
            "DELETE FROM warnings WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (_now(now),),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return int(deleted)


class EventRepository:
    VERDICTS = frozenset({"allow", "review", "block"})

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def add(
        self,
        chat_id: int,
        *,
        verdict: str,
        message_id: int | None = None,
        user_id: int | None = None,
        score: int = 0,
        findings: list[dict[str, Any]] | None = None,
        action: str = "none",
        rule_id: str | None = None,
        now: int | None = None,
    ) -> int:
        if verdict not in self.VERDICTS:
            raise ValueError(f"неизвестный вердикт: {verdict}")
        if not 0 <= score <= 100:
            raise ValueError("score должен быть в диапазоне 0..100")
        payload = json.dumps(findings or [], ensure_ascii=False)
        async with self.conn.execute(
            """
            INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                               findings_json, action, rule_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                message_id,
                user_id,
                verdict,
                score,
                payload,
                action,
                rule_id,
                _now(now),
            ),
        ) as cur:
            event_id = cur.lastrowid
        await self.conn.commit()
        assert event_id is not None
        return event_id

    async def get(self, event_id: int) -> Event | None:
        async with self.conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)) as cur:
            row = await cur.fetchone()
        return Event.from_row(row) if row else None

    async def confirm_auto_delete(self, event_id: int, *, now: int) -> None:
        await self.conn.execute(
            "UPDATE events SET auto_delete_confirmed_at = ? WHERE id = ?",
            (now, event_id),
        )
        await self.conn.commit()

    async def mark_action(self, event_id: int, action: str) -> bool:
        """Атомарно пометить событие решением админа (``manual:*``).

        Возвращает False, если событие уже обработано вручную: это
        защищает от двойного бана при повторном клике по кнопке.
        """
        async with self.conn.execute(
            "UPDATE events SET action = ? WHERE id = ? AND action NOT LIKE 'manual:%'",
            (f"manual:{action}", event_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def recent(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 50,
    ) -> list[Event]:
        query = "SELECT * FROM events"
        params: list[Any] = []
        if chat_id is not None:
            query += " WHERE chat_id = ?"
            params.append(chat_id)
        query += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(_limit(limit))
        async with self.conn.execute(query, params) as cur:
            rows = await cur.fetchall()
        return [Event.from_row(row) for row in rows]


class SettingsRepository:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, key: str, default: str | None = None) -> str | None:
        async with self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row["value"] if row else default

    async def set(self, key: str, value: str, *, now: int | None = None) -> None:
        await self.conn.execute(
            """
            INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, str(value), _now(now)),
        )
        await self.conn.commit()

    async def all(self) -> dict[str, str]:
        async with self.conn.execute("SELECT key, value FROM settings ORDER BY key") as cur:
            rows = await cur.fetchall()
        return {row["key"]: row["value"] for row in rows}


class PendingDeleteRepository:
    """Очередь отложенных удалений сообщений бота (переживает перезапуск)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def add(
        self,
        chat_id: int,
        message_id: int,
        delete_at: int,
        *,
        now: int | None = None,
    ) -> None:
        """Запланировать удаление; повторная запись обновляет срок."""
        await self.conn.execute(
            """
            INSERT INTO pending_deletes(chat_id, message_id, delete_at, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET delete_at = excluded.delete_at
            """,
            (chat_id, message_id, int(delete_at), _now(now)),
        )
        await self.conn.commit()

    async def remove(self, chat_id: int, message_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM pending_deletes WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def list_all(self) -> list[PendingDelete]:
        """Все записи, сначала самые ранние."""
        async with self.conn.execute(
            "SELECT chat_id, message_id, delete_at FROM pending_deletes ORDER BY delete_at, id"
        ) as cur:
            rows = await cur.fetchall()
        return [PendingDelete.from_row(row) for row in rows]

    async def list_due(self, *, now: int | None = None) -> list[PendingDelete]:
        """Записи, срок которых уже наступил."""
        async with self.conn.execute(
            """
            SELECT chat_id, message_id, delete_at FROM pending_deletes
            WHERE delete_at <= ? ORDER BY delete_at, id
            """,
            (_now(now),),
        ) as cur:
            rows = await cur.fetchall()
        return [PendingDelete.from_row(row) for row in rows]


class ImmunityRepository:
    """Временный иммунитет участника: пока ``until > now``, модерация его не трогает."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn
        self._rows = Crud(IMMUNITIES_CRUD, dialect=SQLITE)

    async def grant(
        self,
        chat_id: int,
        user_id: int,
        *,
        until: int,
        granted_by: int | None = None,
        now: int | None = None,
    ) -> None:
        """Выдать иммунитет до ``until``; повторная выдача продлевает срок.

        Заодно чистит протухшие записи, поэтому отдельного фонового
        процесса не нужно. SQL собирается из манифеста ``app.db.schema``;
        порядок и состав выражений прежние.
        """
        timestamp = _now(now)
        purge = self._rows.purge_sql("until", cutoff=timestamp)
        await self.conn.execute(purge.sql, purge.params)
        upsert = self._rows.upsert_sql(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "until": int(until),
                "granted_by": granted_by,
            },
            now=timestamp,
        )
        await self.conn.execute(upsert.sql, upsert.params)
        await self.conn.commit()

    async def until(self, chat_id: int, user_id: int, *, now: int | None = None) -> int | None:
        """Момент окончания иммунитета; ``None``, если его нет или он истёк."""
        timestamp = _now(now)
        row = await self._rows.get(self.conn, {"chat_id": chat_id, "user_id": user_id})
        if row is None:
            return None
        value = int(row["until"])
        return value if value > timestamp else None

    async def is_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> bool:
        return await self.until(chat_id, user_id, now=now) is not None

    async def revoke(self, chat_id: int, user_id: int) -> bool:
        deleted = await self._rows.delete(self.conn, {"chat_id": chat_id, "user_id": user_id})
        await self.conn.commit()
        return deleted

    async def purge_expired(self, *, now: int | None = None) -> int:
        deleted = await self._rows.purge(self.conn, "until", cutoff=_now(now))
        await self.conn.commit()
        return int(deleted)


class ChatRoleRepository:
    """Индекс ролей участников Telegram (``chat_roles``).

    Хранит последний известный статус участника в чате: владелец/админ или нет.
    Это **не** роли сотрудников (``staff``) и не роли организации
    (``portal_roles``) — источником истины остаётся Telegram, здесь лишь кеш,
    который обновляется событием ``chat_member`` и перепроверяется по TTL.
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int, user_id: int) -> ChatRole | None:
        async with self.conn.execute(
            "SELECT * FROM chat_roles WHERE chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        ) as cur:
            row = await cur.fetchone()
        return ChatRole.from_row(row) if row else None

    async def set(
        self,
        chat_id: int,
        user_id: int,
        status: str,
        *,
        is_admin: bool,
        now: int | None = None,
    ) -> None:
        """Записать (или обновить) роль; ``checked_at`` — время этого ответа."""
        await self.conn.execute(
            """
            INSERT INTO chat_roles(chat_id, user_id, status, is_admin, checked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                status = excluded.status,
                is_admin = excluded.is_admin,
                checked_at = excluded.checked_at
            """,
            (int(chat_id), int(user_id), str(status), 1 if is_admin else 0, _now(now)),
        )
        await self.conn.commit()

    async def invalidate(self, chat_id: int, user_id: int) -> bool:
        """Удалить запись: следующий вопрос снова пойдёт в Telegram."""
        async with self.conn.execute(
            "DELETE FROM chat_roles WHERE chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


def _limit(value: int) -> int:
    return max(1, min(int(value), 500))


@dataclass(frozen=True, slots=True)
class Repositories:
    """Набор репозиториев на одном соединении, для инъекции в хендлеры."""

    chats: ChatRepository
    filters: FilterRepository
    whitelist: WhitelistRepository
    warnings: WarningRepository
    events: EventRepository
    settings: SettingsRepository
    pending_deletes: PendingDeleteRepository
    seen_users: SeenUsersRepository
    punishments: PunishmentRepository
    immunities: ImmunityRepository
    staff: StaffRepository
    chat_roles: ChatRoleRepository

    @classmethod
    def from_connection(cls, conn: aiosqlite.Connection) -> Repositories:
        return cls(
            chats=ChatRepository(conn),
            filters=FilterRepository(conn),
            whitelist=WhitelistRepository(conn),
            warnings=WarningRepository(conn),
            events=EventRepository(conn),
            settings=SettingsRepository(conn),
            pending_deletes=PendingDeleteRepository(conn),
            seen_users=SeenUsersRepository(conn),
            punishments=PunishmentRepository(conn),
            immunities=ImmunityRepository(conn),
            staff=StaffRepository(conn),
            chat_roles=ChatRoleRepository(conn),
        )


# --- manual moderation: seen_users, punishments (миграция 003) -----------------


class SeenUsersRepository:
    """Кого бот видел в чате: поиск по @нику и время вступления."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def touch(
        self,
        chat_id: int,
        user_id: int,
        *,
        username: str | None = None,
        full_name: str = "",
        joined: bool = False,
        now: int | None = None,
    ) -> bool:
        """Запомнить или обновить участника; ``joined`` — только что вступил.

        Возвращает True, если участник в этом чате встретился впервые: это
        признак первого сообщения. ``first_seen`` при обновлении не меняется,
        поэтому сравнение с текущим временем отличает INSERT от UPDATE.
        """
        timestamp = _now(now)
        name = (username or "").lstrip("@") or None
        async with self.conn.execute(
            """
            INSERT INTO seen_users(chat_id, user_id, username, full_name,
                                   first_seen, last_seen, joined_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                last_seen = excluded.last_seen,
                joined_at = COALESCE(excluded.joined_at, seen_users.joined_at)
            RETURNING first_seen
            """,
            (
                chat_id,
                user_id,
                name,
                full_name,
                timestamp,
                timestamp,
                timestamp if joined else None,
            ),
        ) as cur:
            row = await cur.fetchone()
        is_new = bool(row) and row[0] == timestamp
        if name is not None:
            # Ник мог перейти к другому человеку: у прежнего владельца он устарел.
            await self.conn.execute(
                """
                UPDATE seen_users SET username = NULL
                WHERE chat_id = ? AND user_id <> ? AND username = ? COLLATE NOCASE
                """,
                (chat_id, user_id, name),
            )
        await self.conn.commit()
        return is_new

    async def get(self, chat_id: int, user_id: int) -> SeenUser | None:
        async with self.conn.execute(
            "SELECT * FROM seen_users WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return SeenUser.from_row(row) if row else None

    async def find_by_username(self, chat_id: int, username: str) -> SeenUser | None:
        """Участник чата по нику без учёта регистра и ``@``; самый свежий из совпавших."""
        name = username.lstrip("@")
        if not name:
            return None
        async with self.conn.execute(
            """
            SELECT * FROM seen_users
            WHERE chat_id = ? AND username = ? COLLATE NOCASE
            ORDER BY last_seen DESC LIMIT 1
            """,
            (chat_id, name),
        ) as cur:
            row = await cur.fetchone()
        return SeenUser.from_row(row) if row else None


class PunishmentRepository:
    """Журнал наказаний: автоматических (конвейер) и ручных (команды)."""

    KINDS = frozenset({"mute", "ban", "kick", "warn"})
    SOURCES = frozenset({"auto", "manual"})

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def add(
        self,
        chat_id: int,
        user_id: int,
        kind: str,
        *,
        source: str,
        until: int | None = None,
        moderator_id: int | None = None,
        reason: str = "",
        event_id: int | None = None,
        now: int | None = None,
    ) -> int:
        if kind not in self.KINDS:
            raise ValueError(f"неизвестный вид наказания: {kind}")
        if source not in self.SOURCES:
            raise ValueError(f"неизвестный источник наказания: {source}")
        async with self.conn.execute(
            """
            INSERT INTO punishments(chat_id, user_id, kind, until, source, moderator_id,
                                    reason, event_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, kind, until, source, moderator_id, reason, event_id, _now(now)),
        ) as cur:
            punishment_id = cur.lastrowid
        await self.conn.commit()
        assert punishment_id is not None
        return punishment_id

    async def get(self, punishment_id: int) -> PunishmentRecord | None:
        async with self.conn.execute(
            "SELECT * FROM punishments WHERE id = ?", (punishment_id,)
        ) as cur:
            row = await cur.fetchone()
        return PunishmentRecord.from_row(row) if row else None

    async def list_for_user(
        self, chat_id: int, user_id: int, *, limit: int = 50
    ) -> list[PunishmentRecord]:
        """История наказаний участника, сначала новые."""
        async with self.conn.execute(
            """
            SELECT * FROM punishments WHERE chat_id = ? AND user_id = ?
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (chat_id, user_id, _limit(limit)),
        ) as cur:
            rows = await cur.fetchall()
        return [PunishmentRecord.from_row(row) for row in rows]

    async def list_active(
        self,
        chat_id: int,
        user_id: int,
        *,
        kinds: tuple[str, ...] = ("mute", "ban"),
        now: int | None = None,
    ) -> list[PunishmentRecord]:
        """Не снятые и не истёкшие наказания указанных видов."""
        marks = ", ".join("?" for _ in kinds)
        async with self.conn.execute(
            f"""
            SELECT * FROM punishments
            WHERE chat_id = ? AND user_id = ? AND kind IN ({marks})
              AND revoked_at IS NULL AND (until IS NULL OR until > ?)
            ORDER BY created_at DESC, id DESC
            """,
            (chat_id, user_id, *kinds, _now(now)),
        ) as cur:
            rows = await cur.fetchall()
        return [PunishmentRecord.from_row(row) for row in rows]

    async def revoke(self, punishment_id: int, *, now: int | None = None) -> bool:
        async with self.conn.execute(
            "UPDATE punishments SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (_now(now), punishment_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def revoke_active(
        self,
        chat_id: int,
        user_id: int,
        kinds: tuple[str, ...],
        *,
        now: int | None = None,
    ) -> int:
        """Пометить снятыми все действующие наказания видов ``kinds`` (unmute/unban/unwarn)."""
        timestamp = _now(now)
        marks = ", ".join("?" for _ in kinds)
        async with self.conn.execute(
            f"""
            UPDATE punishments SET revoked_at = ?
            WHERE chat_id = ? AND user_id = ? AND kind IN ({marks})
              AND revoked_at IS NULL AND (until IS NULL OR until > ?)
            """,
            (timestamp, chat_id, user_id, *kinds, timestamp),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return int(changed)
