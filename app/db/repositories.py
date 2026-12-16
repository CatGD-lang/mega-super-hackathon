"""Репозитории: чаты, фильтры, белый список, варны, события, настройки."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Literal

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
from app.services.staff import ROLES, StaffMember, StaffRepository

Platform = Literal["telegram", "vk"]


class _PlatformRepository:
    def __init__(self, conn: aiosqlite.Connection, *, platform: Platform = "telegram") -> None:
        if platform not in ("telegram", "vk"):
            raise ValueError("неизвестная платформа")
        self.conn = conn
        self.platform = platform


def _now(now: int | None) -> int:
    return int(time.time()) if now is None else int(now)


_WARNING_SNAPSHOT = """(platform = 'telegram' OR EXISTS (
    SELECT 1 FROM chats c WHERE c.platform = warnings.platform AND c.chat_id = warnings.chat_id
       AND c.org_id IS warnings.org_id
))"""

_PUNISHMENT_SNAPSHOT = """(platform = 'telegram' OR EXISTS (
    SELECT 1 FROM chats c WHERE c.platform = punishments.platform
       AND c.chat_id = punishments.chat_id AND c.org_id IS punishments.org_id
))"""


class ChatRepository(_PlatformRepository):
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

    async def get(self, chat_id: int) -> Chat | None:
        async with self.conn.execute(
            "SELECT * FROM chats WHERE platform = ? AND chat_id = ?", (self.platform, chat_id)
        ) as cur:
            row = await cur.fetchone()
        return Chat.from_row(row) if row else None

    async def get_or_create(
        self,
        chat_id: int,
        *,
        title: str | None = None,
        now: int | None = None,
    ) -> Chat:
        if self.platform == "vk":
            raise ValueError("используйте VK-аллокатор чатов")
        timestamp = _now(now)
        await self.conn.execute(
            """
            INSERT INTO chats(platform, chat_id, title, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = COALESCE(excluded.title, chats.title),
                updated_at = excluded.updated_at
            WHERE chats.platform = excluded.platform
            """,
            (self.platform, chat_id, title, timestamp, timestamp),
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
        values = [*fields.values(), self.platform, chat_id]
        async with self.conn.execute(
            f"UPDATE chats SET {assignments} WHERE platform = ? AND chat_id = ?", values
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return await self.get(chat_id) if changed else None

    async def list_enabled(self) -> list[Chat]:
        async with self.conn.execute(
            "SELECT * FROM chats WHERE platform = ? AND enabled = 1 ORDER BY chat_id",
            (self.platform,),
        ) as cur:
            rows = await cur.fetchall()
        return [Chat.from_row(row) for row in rows]


class FilterRepository(_PlatformRepository):
    _COLUMNS = "chat_id, detector, enabled, weight, threshold, options_json"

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
        await self.conn.execute(
            """
            INSERT INTO chat_filters(platform, chat_id, detector, enabled, weight,
                                     threshold, options_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, detector) DO UPDATE SET
                enabled = excluded.enabled, weight = excluded.weight,
                threshold = excluded.threshold, options_json = excluded.options_json
            """,
            (
                self.platform,
                chat_id,
                detector,
                int(bool(enabled)),
                weight,
                threshold,
                json.dumps(options or {}, ensure_ascii=False, sort_keys=True),
            ),
        )
        await self.conn.commit()
        result = await self.get(chat_id, detector)
        assert result is not None
        return result

    async def get(self, chat_id: int, detector: str) -> ChatFilter | None:
        async with self.conn.execute(
            f"SELECT {self._COLUMNS} FROM chat_filters "
            "WHERE platform = ? AND chat_id = ? AND detector = ?",
            (self.platform, chat_id, detector),
        ) as cur:
            row = await cur.fetchone()
        return ChatFilter.from_row(row) if row else None

    async def list(self, chat_id: int) -> list[ChatFilter]:
        async with self.conn.execute(
            f"SELECT {self._COLUMNS} FROM chat_filters "
            "WHERE platform = ? AND chat_id = ? ORDER BY detector",
            (self.platform, chat_id),
        ) as cur:
            rows = await cur.fetchall()
        return [ChatFilter.from_row(row) for row in rows]

    async def delete(self, chat_id: int, detector: str) -> bool:
        async with self.conn.execute(
            "DELETE FROM chat_filters WHERE platform = ? AND chat_id = ? AND detector = ?",
            (self.platform, chat_id, detector),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


class WhitelistRepository(_PlatformRepository):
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
            INSERT INTO whitelist(platform, chat_id, user_id, added_by, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, user_id) DO NOTHING
            """,
            (self.platform, chat_id, user_id, added_by, reason, _now(now)),
        ) as cur:
            added = cur.rowcount
        await self.conn.commit()
        return bool(added)

    async def remove(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM whitelist WHERE platform = ? AND chat_id = ? AND user_id = ?",
            (self.platform, chat_id, user_id),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)

    async def is_whitelisted(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM whitelist WHERE platform = ? AND chat_id = ? AND user_id = ?",
            (self.platform, chat_id, user_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def list(self, chat_id: int) -> list[WhitelistEntry]:
        async with self.conn.execute(
            """SELECT chat_id, user_id, added_by, reason, created_at FROM whitelist
               WHERE platform = ? AND chat_id = ? ORDER BY user_id""",
            (self.platform, chat_id),
        ) as cur:
            rows = await cur.fetchall()
        return [WhitelistEntry.from_row(row) for row in rows]


class WarningRepository(_PlatformRepository):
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
            INSERT INTO warnings(platform, chat_id, user_id, moderator_id, rule_id, reason,
                                 created_at, expires_at, org_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                    (SELECT org_id FROM chats WHERE platform = 'vk' AND platform = ?
                     AND chat_id = ?))
            """,
            (
                self.platform,
                chat_id,
                user_id,
                moderator_id,
                rule_id,
                reason,
                timestamp,
                expires_at,
                self.platform,
                chat_id,
            ),
        ) as cur:
            warning_id = cur.lastrowid
        await self.conn.commit()
        assert warning_id is not None
        return warning_id

    async def count_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int:
        async with self.conn.execute(
            f"""
            SELECT COUNT(*) FROM warnings
            WHERE platform = ? AND chat_id = ? AND user_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
              AND {_WARNING_SNAPSHOT}
            """,
            (self.platform, chat_id, user_id, _now(now)),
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
            f"""
            SELECT id, chat_id, user_id, moderator_id, rule_id, reason, created_at,
                   expires_at, revoked_at FROM warnings
            WHERE platform = ? AND chat_id = ? AND user_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
              AND {_WARNING_SNAPSHOT}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (self.platform, chat_id, user_id, _now(now), _limit(limit)),
        ) as cur:
            rows = await cur.fetchall()
        return [Warning.from_row(row) for row in rows]

    async def revoke(
        self, warning_id: int, *, now: int | None = None, chat_id: int | None = None
    ) -> bool:
        if self.platform == "vk" and chat_id is None:
            raise ValueError("для VK требуется chat_id")
        async with self.conn.execute(
            f"""UPDATE warnings SET revoked_at = ? WHERE platform = ? AND id = ?
                AND revoked_at IS NULL AND (? IS NULL OR chat_id = ?) AND {_WARNING_SNAPSHOT}""",
            (_now(now), self.platform, warning_id, chat_id, chat_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def revoke_all_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int:
        """Обнулить счётчик: отозвать все действующие варны (история остаётся)."""
        timestamp = _now(now)
        async with self.conn.execute(
            f"""
            UPDATE warnings SET revoked_at = ?
            WHERE platform = ? AND chat_id = ? AND user_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
              AND {_WARNING_SNAPSHOT}
            """,
            (timestamp, self.platform, chat_id, user_id, timestamp),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return int(changed)

    async def purge_expired(self, *, now: int | None = None) -> int:
        async with self.conn.execute(
            "DELETE FROM warnings WHERE platform = ? AND expires_at <= ?",
            (self.platform, _now(now)),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return int(deleted)


class EventRepository(_PlatformRepository):
    VERDICTS = frozenset({"allow", "review", "block"})
    _COLUMNS = (
        "id, chat_id, message_id, user_id, verdict, score, findings_json, action, rule_id, "
        "created_at"
    )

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
        bot_id: int | None = None,
    ) -> int:
        if verdict not in self.VERDICTS:
            raise ValueError(f"неизвестный вердикт: {verdict}")
        if not 0 <= score <= 100:
            raise ValueError("score должен быть в диапазоне 0..100")
        payload = json.dumps(findings or [], ensure_ascii=False)
        # Take bot provenance and VK org snapshot from the same chat row as the insert.
        # TG retains historical events for chats without a registry row.
        async with self.conn.execute(
            """
            INSERT INTO events(platform, chat_id, message_id, user_id, verdict, score,
                               findings_json, action, rule_id, created_at, bot_id, org_id)
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   CASE WHEN c.platform = 'vk' THEN c.org_id END
            FROM (SELECT 1) AS seed LEFT JOIN chats c ON c.platform = ? AND c.chat_id = ?
            WHERE ? = 'telegram' OR (c.platform = 'vk' AND c.bot_id = ?)
            RETURNING id
            """,
            (
                self.platform,
                chat_id,
                message_id,
                user_id,
                verdict,
                score,
                payload,
                action,
                rule_id,
                _now(now),
                bot_id,
                self.platform,
                chat_id,
                self.platform,
                bot_id,
            ),
        ) as cur:
            row = await cur.fetchone()
        await self.conn.commit()
        if row is None:
            raise ValueError("чат не принадлежит боту")
        return int(row[0])

    def _scope(self, chat_id: int | None, bot_id: int | None) -> tuple[str, tuple[Any, ...]]:
        if self.platform == "vk":
            if chat_id is None or bot_id is None:
                raise ValueError("для VK требуются chat_id и bot_id")
            return (
                "platform = ? AND chat_id = ? AND bot_id = ? AND EXISTS ("
                "SELECT 1 FROM chats c WHERE c.platform = events.platform "
                "AND c.chat_id = events.chat_id AND c.bot_id = events.bot_id "
                "AND c.org_id IS events.org_id)",
                (self.platform, chat_id, bot_id),
            )
        if chat_id is not None:
            return "platform = ? AND chat_id = ?", (self.platform, chat_id)
        return "platform = ?", (self.platform,)

    async def get(
        self, event_id: int, *, chat_id: int | None = None, bot_id: int | None = None
    ) -> Event | None:
        scope, params = self._scope(chat_id, bot_id)
        async with self.conn.execute(
            f"SELECT {self._COLUMNS} FROM events WHERE {scope} AND id = ?", (*params, event_id)
        ) as cur:
            row = await cur.fetchone()
        return Event.from_row(row) if row else None

    async def confirm_auto_delete(
        self, event_id: int, *, now: int, chat_id: int | None = None, bot_id: int | None = None
    ) -> None:
        scope, params = self._scope(chat_id, bot_id)
        await self.conn.execute(
            f"UPDATE events SET auto_delete_confirmed_at = ? WHERE {scope} AND id = ?",
            (now, *params, event_id),
        )
        await self.conn.commit()

    async def mark_action(
        self, event_id: int, action: str, *, chat_id: int | None = None, bot_id: int | None = None
    ) -> bool:
        """Атомарно пометить событие решением админа (``manual:*``).

        Возвращает False, если событие уже обработано вручную: это
        защищает от двойного бана при повторном клике по кнопке.
        """
        scope, params = self._scope(chat_id, bot_id)
        async with self.conn.execute(
            f"UPDATE events SET action = ? WHERE {scope} AND id = ? AND action NOT LIKE 'manual:%'",
            (f"manual:{action}", *params, event_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def recent(
        self,
        *,
        chat_id: int | None = None,
        limit: int = 50,
        bot_id: int | None = None,
    ) -> list[Event]:
        scope, params = self._scope(chat_id, bot_id)
        async with self.conn.execute(
            f"SELECT {self._COLUMNS} FROM events WHERE {scope} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, _limit(limit)),
        ) as cur:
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


class PendingDeleteRepository(_PlatformRepository):
    """Очередь отложенных удалений сообщений бота (переживает перезапуск)."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        platform: Platform = "telegram",
        bot_id: int | None = None,
    ) -> None:
        super().__init__(conn, platform=platform)
        if platform == "vk" and (type(bot_id) is not int or bot_id <= 0):
            raise ValueError("для VK требуется bot_id")
        self._bot_id = bot_id

    def _scope(self) -> tuple[str, tuple[Any, ...]]:
        if self.platform == "vk":
            return "platform = ? AND bot_id = ?", (self.platform, self._bot_id)
        return "platform = ?", (self.platform,)

    async def add(
        self,
        chat_id: int,
        message_id: int,
        delete_at: int,
        *,
        now: int | None = None,
    ) -> None:
        """Запланировать удаление; повторная запись обновляет срок."""
        values = (chat_id, message_id, int(delete_at), _now(now))
        if self.platform == "vk":
            async with self.conn.execute(
                """
                INSERT INTO pending_deletes(platform, chat_id, message_id, delete_at,
                                            created_at, bot_id)
                SELECT 'vk', ?, ?, ?, ?, bot_id FROM chats
                WHERE platform = 'vk' AND chat_id = ? AND bot_id = ?
                ON CONFLICT(platform, bot_id, chat_id, message_id) WHERE platform = 'vk'
                DO UPDATE SET delete_at = excluded.delete_at
                """,
                (*values, chat_id, self._bot_id),
            ) as cur:
                changed = cur.rowcount
            await self.conn.commit()
            if not changed:
                raise ValueError("чат не принадлежит боту")
            return
        await self.conn.execute(
            """
            INSERT INTO pending_deletes(platform, chat_id, message_id, delete_at, created_at)
            VALUES ('telegram', ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, message_id) WHERE platform = 'telegram'
            DO UPDATE SET delete_at = excluded.delete_at
            """,
            values,
        )
        await self.conn.commit()

    async def remove(self, chat_id: int, message_id: int) -> bool:
        scope, params = self._scope()
        async with self.conn.execute(
            f"DELETE FROM pending_deletes WHERE {scope} AND chat_id = ? AND message_id = ?",
            (*params, chat_id, message_id),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def list_all(self) -> list[PendingDelete]:
        """Все записи, сначала самые ранние."""
        return await self._list()

    async def list_due(self, *, now: int | None = None) -> list[PendingDelete]:
        """Записи, срок которых уже наступил."""
        return await self._list(_now(now))

    async def _list(self, due_at: int | None = None) -> list[PendingDelete]:
        scope, params = self._scope()
        if due_at is not None:
            scope += " AND delete_at <= ?"
            params += (due_at,)
        async with self.conn.execute(
            f"""SELECT chat_id, message_id, delete_at FROM pending_deletes
                WHERE {scope} ORDER BY delete_at, id""",
            params,
        ) as cur:
            rows = await cur.fetchall()
        return [PendingDelete.from_row(row) for row in rows]


class ImmunityRepository(_PlatformRepository):
    """Временный иммунитет участника: пока ``until > now``, модерация его не трогает."""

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
        процесса не нужно.
        """
        timestamp = _now(now)
        await self.conn.execute(
            """DELETE FROM immunities WHERE platform = ? AND "until" <= ?
               AND (platform = 'telegram' OR chat_id = ?)""",
            (self.platform, timestamp, chat_id),
        )
        await self.conn.execute(
            """
            INSERT INTO immunities(platform, chat_id, user_id, "until", granted_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                "until" = excluded."until", granted_by = excluded.granted_by,
                created_at = excluded.created_at
            """,
            (self.platform, chat_id, user_id, int(until), granted_by, timestamp),
        )
        await self.conn.commit()

    async def until(self, chat_id: int, user_id: int, *, now: int | None = None) -> int | None:
        """Момент окончания иммунитета; ``None``, если его нет или он истёк."""
        timestamp = _now(now)
        async with self.conn.execute(
            'SELECT "until" FROM immunities WHERE platform = ? AND chat_id = ? AND user_id = ?',
            (self.platform, chat_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        value = int(row["until"])
        return value if value > timestamp else None

    async def is_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> bool:
        return await self.until(chat_id, user_id, now=now) is not None

    async def revoke(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM immunities WHERE platform = ? AND chat_id = ? AND user_id = ?",
            (self.platform, chat_id, user_id),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)

    async def purge_expired(self, *, now: int | None = None) -> int:
        async with self.conn.execute(
            'DELETE FROM immunities WHERE platform = ? AND "until" <= ?',
            (self.platform, _now(now)),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return int(deleted)


class ChatRoleRepository(_PlatformRepository):
    """Индекс ролей участников Telegram (``chat_roles``).

    Хранит последний известный статус участника в чате: владелец/админ или нет.
    Это **не** роли сотрудников (``staff``) и не роли организации
    (``portal_roles``) — источником истины остаётся Telegram, здесь лишь кеш,
    который обновляется событием ``chat_member`` и перепроверяется по TTL.
    """

    async def get(self, chat_id: int, user_id: int) -> ChatRole | None:
        async with self.conn.execute(
            """SELECT chat_id, user_id, status, is_admin, checked_at FROM chat_roles
               WHERE platform = ? AND chat_id = ? AND user_id = ?""",
            (self.platform, int(chat_id), int(user_id)),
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
            INSERT INTO chat_roles(platform, chat_id, user_id, status, is_admin, checked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                status = excluded.status,
                is_admin = excluded.is_admin,
                checked_at = excluded.checked_at
            """,
            (
                self.platform,
                int(chat_id),
                int(user_id),
                str(status),
                int(bool(is_admin)),
                _now(now),
            ),
        )
        await self.conn.commit()

    async def invalidate(self, chat_id: int, user_id: int) -> bool:
        """Удалить запись: следующий вопрос снова пойдёт в Telegram."""
        async with self.conn.execute(
            "DELETE FROM chat_roles WHERE platform = ? AND chat_id = ? AND user_id = ?",
            (self.platform, int(chat_id), int(user_id)),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


def _limit(value: int) -> int:
    return max(1, min(int(value), 500))


class _TelegramStaffRepository(StaffRepository):
    """Legacy StaffRepository contract, with TG-only SQL on the common schema."""

    async def get_role(self, chat_id: int, user_id: int) -> str | None:
        async with self.conn.execute(
            "SELECT role FROM staff WHERE platform = 'telegram' AND chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def set_role(
        self,
        chat_id: int,
        user_id: int,
        role: str,
        *,
        added_by: int | None = None,
        now: int | None = None,
    ) -> str:
        if role not in ROLES:
            raise ValueError(f"неизвестная роль: {role}")
        previous = await self.get_role(chat_id, user_id)
        if previous == role:
            return "same"
        await self.conn.execute(
            """
            INSERT INTO staff(platform, chat_id, user_id, role, added_by, created_at)
            VALUES ('telegram', ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET role = excluded.role,
                                                                added_by = excluded.added_by
            """,
            (int(chat_id), int(user_id), role, added_by, _now(now)),
        )
        await self.conn.commit()
        return "added" if previous is None else "changed"

    async def remove(self, chat_id: int, user_id: int) -> bool:
        async with self.conn.execute(
            "DELETE FROM staff WHERE platform = 'telegram' AND chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return bool(changed)

    async def list(self, chat_id: int) -> list[StaffMember]:
        async with self.conn.execute(
            """SELECT chat_id, user_id, role, added_by, created_at FROM staff
               WHERE platform = 'telegram' AND chat_id = ? ORDER BY role, created_at, user_id""",
            (int(chat_id),),
        ) as cur:
            return [StaffMember(*row) for row in await cur.fetchall()]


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
    def from_connection(
        cls, conn: aiosqlite.Connection, *, platform: Platform = "telegram"
    ) -> Repositories:
        if platform != "telegram":
            raise ValueError("для VK используйте ScopedStore")
        return cls(
            chats=ChatRepository(conn, platform=platform),
            filters=FilterRepository(conn, platform=platform),
            whitelist=WhitelistRepository(conn, platform=platform),
            warnings=WarningRepository(conn, platform=platform),
            events=EventRepository(conn, platform=platform),
            settings=SettingsRepository(conn),
            pending_deletes=PendingDeleteRepository(conn, platform=platform),
            seen_users=SeenUsersRepository(conn, platform=platform),
            punishments=PunishmentRepository(conn, platform=platform),
            immunities=ImmunityRepository(conn, platform=platform),
            staff=_TelegramStaffRepository(conn),
            chat_roles=ChatRoleRepository(conn, platform=platform),
        )


# --- manual moderation: seen_users, punishments (миграция 003) -----------------


class SeenUsersRepository(_PlatformRepository):
    """Кого бот видел в чате: поиск по @нику и время вступления."""

    _COLUMNS = "chat_id, user_id, username, full_name, first_seen, last_seen, joined_at"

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
            INSERT INTO seen_users(platform, chat_id, user_id, username, full_name,
                                    first_seen, last_seen, joined_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, chat_id, user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                last_seen = excluded.last_seen,
                joined_at = COALESCE(excluded.joined_at, seen_users.joined_at)
            RETURNING first_seen
            """,
            (
                self.platform,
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
                WHERE platform = ? AND chat_id = ? AND user_id <> ? AND username = ? COLLATE NOCASE
                """,
                (self.platform, chat_id, user_id, name),
            )
        await self.conn.commit()
        return is_new

    async def get(self, chat_id: int, user_id: int) -> SeenUser | None:
        async with self.conn.execute(
            f"SELECT {self._COLUMNS} FROM seen_users "
            "WHERE platform = ? AND chat_id = ? AND user_id = ?",
            (self.platform, chat_id, user_id),
        ) as cur:
            row = await cur.fetchone()
        return SeenUser.from_row(row) if row else None

    async def find_by_username(self, chat_id: int, username: str) -> SeenUser | None:
        """Участник чата по нику без учёта регистра и ``@``; самый свежий из совпавших."""
        name = username.lstrip("@")
        if not name:
            return None
        async with self.conn.execute(
            f"""
            SELECT {self._COLUMNS} FROM seen_users
            WHERE platform = ? AND chat_id = ? AND username = ? COLLATE NOCASE
            ORDER BY last_seen DESC LIMIT 1
            """,
            (self.platform, chat_id, name),
        ) as cur:
            row = await cur.fetchone()
        return SeenUser.from_row(row) if row else None


class PunishmentRepository(_PlatformRepository):
    """Журнал наказаний: автоматических (конвейер) и ручных (команды)."""

    KINDS = frozenset({"mute", "ban", "kick", "warn"})
    SOURCES = frozenset({"auto", "manual"})
    _COLUMNS = (
        "id, chat_id, user_id, kind, until, source, moderator_id, reason, "
        "event_id, created_at, revoked_at"
    )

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
        effect: Literal["native", "emulated"] | None = None,
    ) -> int:
        if kind not in self.KINDS:
            raise ValueError(f"неизвестный вид наказания: {kind}")
        if source not in self.SOURCES:
            raise ValueError(f"неизвестный источник наказания: {source}")
        if effect not in (None, "native", "emulated"):
            raise ValueError("неизвестный тип эффекта")
        async with self.conn.execute(
            """
            INSERT INTO punishments(platform, chat_id, user_id, kind, until, source, moderator_id,
                                    reason, event_id, created_at, org_id, effect)
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN c.platform = 'vk' THEN c.org_id END, ?
            FROM (SELECT 1) AS seed LEFT JOIN chats c ON c.platform = ? AND c.chat_id = ?
            WHERE ? = 'telegram' OR (
                c.platform = 'vk' AND (? IS NULL OR EXISTS (
                    SELECT 1 FROM events e WHERE e.platform = c.platform AND e.chat_id = c.chat_id
                       AND e.id = ? AND e.bot_id = c.bot_id AND e.org_id IS c.org_id
                ))
            )
            RETURNING id
            """,
            (
                self.platform,
                chat_id,
                user_id,
                kind,
                until,
                source,
                moderator_id,
                reason,
                event_id,
                _now(now),
                effect,
                self.platform,
                chat_id,
                self.platform,
                event_id,
                event_id,
            ),
        ) as cur:
            row = await cur.fetchone()
        await self.conn.commit()
        if row is None:
            raise ValueError("чат или событие не принадлежит текущему scope")
        return int(row[0])

    async def get(
        self, punishment_id: int, *, chat_id: int | None = None
    ) -> PunishmentRecord | None:
        if self.platform == "vk" and chat_id is None:
            raise ValueError("для VK требуется chat_id")
        async with self.conn.execute(
            f"""SELECT {self._COLUMNS} FROM punishments WHERE platform = ? AND id = ?
                AND (? IS NULL OR chat_id = ?) AND {_PUNISHMENT_SNAPSHOT}""",
            (self.platform, punishment_id, chat_id, chat_id),
        ) as cur:
            row = await cur.fetchone()
        return PunishmentRecord.from_row(row) if row else None

    async def list_for_user(
        self, chat_id: int, user_id: int, *, limit: int = 50
    ) -> list[PunishmentRecord]:
        """История наказаний участника, сначала новые."""
        async with self.conn.execute(
            f"""
            SELECT {self._COLUMNS} FROM punishments
            WHERE platform = ? AND chat_id = ? AND user_id = ?
              AND {_PUNISHMENT_SNAPSHOT}
            ORDER BY created_at DESC, id DESC LIMIT ?
            """,
            (self.platform, chat_id, user_id, _limit(limit)),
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
            SELECT {self._COLUMNS} FROM punishments
            WHERE platform = ? AND chat_id = ? AND user_id = ? AND kind IN ({marks})
              AND revoked_at IS NULL AND (until IS NULL OR until > ?)
              AND {_PUNISHMENT_SNAPSHOT}
            ORDER BY created_at DESC, id DESC
            """,
            (self.platform, chat_id, user_id, *kinds, _now(now)),
        ) as cur:
            rows = await cur.fetchall()
        return [PunishmentRecord.from_row(row) for row in rows]

    async def revoke(
        self, punishment_id: int, *, now: int | None = None, chat_id: int | None = None
    ) -> bool:
        if self.platform == "vk" and chat_id is None:
            raise ValueError("для VK требуется chat_id")
        async with self.conn.execute(
            f"""UPDATE punishments SET revoked_at = ? WHERE platform = ? AND id = ?
                AND revoked_at IS NULL AND (? IS NULL OR chat_id = ?)
                AND {_PUNISHMENT_SNAPSHOT}""",
            (_now(now), self.platform, punishment_id, chat_id, chat_id),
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
            WHERE platform = ? AND chat_id = ? AND user_id = ? AND kind IN ({marks})
              AND revoked_at IS NULL AND (until IS NULL OR until > ?)
              AND {_PUNISHMENT_SNAPSHOT}
            """,
            (timestamp, self.platform, chat_id, user_id, *kinds, timestamp),
        ) as cur:
            changed = cur.rowcount
        await self.conn.commit()
        return int(changed)
