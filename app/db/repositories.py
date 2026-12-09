"""Репозитории: чаты, фильтры, белый список, варны, события, настройки."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import aiosqlite


def _now(now: int | None) -> int:
    return int(time.time()) if now is None else int(now)


@dataclass(frozen=True, slots=True)
class Chat:
    chat_id: int
    title: str | None
    enabled: bool
    mode: str
    review_threshold: int
    block_threshold: int
    max_warnings: int
    mute_duration: int
    ban_duration: int
    log_channel_id: int | None
    first_message_action: str
    edit_policy: str
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> Chat:
        data = dict(row)
        data["enabled"] = bool(data["enabled"])
        return cls(**data)


@dataclass(frozen=True, slots=True)
class ChatFilter:
    chat_id: int
    detector: str
    enabled: bool
    weight: float
    threshold: int | None
    options: dict[str, Any]

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> ChatFilter:
        data = dict(row)
        data["enabled"] = bool(data["enabled"])
        data["options"] = json.loads(data.pop("options_json"))
        return cls(**data)


@dataclass(frozen=True, slots=True)
class WhitelistEntry:
    chat_id: int
    user_id: int
    added_by: int | None
    reason: str
    created_at: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> WhitelistEntry:
        return cls(**dict(row))


@dataclass(frozen=True, slots=True)
class Warning:
    id: int
    chat_id: int
    user_id: int
    moderator_id: int | None
    rule_id: str | None
    reason: str
    created_at: int
    expires_at: int | None
    revoked_at: int | None

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> Warning:
        return cls(**dict(row))


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    chat_id: int
    message_id: int | None
    user_id: int | None
    verdict: str
    score: int
    findings: list[dict[str, Any]]
    action: str
    rule_id: str | None
    created_at: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> Event:
        data = dict(row)
        data["findings"] = json.loads(data.pop("findings_json"))
        return cls(**data)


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
        payload = json.dumps(options or {}, ensure_ascii=False, sort_keys=True)
        await self.conn.execute(
            """
            INSERT INTO chat_filters(chat_id, detector, enabled, weight, threshold, options_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, detector) DO UPDATE SET
                enabled = excluded.enabled,
                weight = excluded.weight,
                threshold = excluded.threshold,
                options_json = excluded.options_json
            """,
            (chat_id, detector, int(bool(enabled)), weight, threshold, payload),
        )
        await self.conn.commit()
        result = await self.get(chat_id, detector)
        assert result is not None
        return result

    async def get(self, chat_id: int, detector: str) -> ChatFilter | None:
        async with self.conn.execute(
            "SELECT * FROM chat_filters WHERE chat_id = ? AND detector = ?",
            (chat_id, detector),
        ) as cur:
            row = await cur.fetchone()
        return ChatFilter.from_row(row) if row else None

    async def list(self, chat_id: int) -> list[ChatFilter]:
        async with self.conn.execute(
            "SELECT * FROM chat_filters WHERE chat_id = ? ORDER BY detector",
            (chat_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [ChatFilter.from_row(row) for row in rows]

    async def delete(self, chat_id: int, detector: str) -> bool:
        async with self.conn.execute(
            "DELETE FROM chat_filters WHERE chat_id = ? AND detector = ?",
            (chat_id, detector),
        ) as cur:
            deleted = cur.rowcount
        await self.conn.commit()
        return bool(deleted)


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


@dataclass(frozen=True, slots=True)
class PendingDelete:
    chat_id: int
    message_id: int
    delete_at: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> PendingDelete:
        return cls(
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            delete_at=row["delete_at"],
        )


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
        )
