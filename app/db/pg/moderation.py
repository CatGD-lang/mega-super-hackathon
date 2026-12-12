"""PostgreSQL-реализация домена модерации: фасеты ``Store`` из контракта.

Модуль закрывает ровно ту часть контракта, которую на SQLite делает
``app.db.repositories``: чаты и их настройки, фильтры детекторов, белый список,
варны, журнал событий, настройки, отложенные удаления, участников, наказания и
иммунитет. Эталон поведения — ``app/db/repositories.py`` (паритет обязателен),
имена таблиц/колонок — ``db/pg/schema.sql``.

Конвенции (совпадают с эталоном, поэтому ``from_row`` общий на два бэкенда):

* время — unix-секунды в BIGINT, ``now`` всегда прокидывается аргументом
  (внутри запросов ``time.time()`` не вызывается: тесты морозят время);
* наружу отдаются DTO из ``app.db.contract.models``, построенные из строк с
  колонками «как в SQLite»: JSONB отдаётся текстом
  (``findings::text AS findings_json``, ``options_json::text AS options_json``),
  иначе ``from_row`` получил бы нестроковый объект драйвера;
* ошибки драйвера переводятся в ``Conflict``/``ValidationFailed``/
  ``Unavailable`` (см. ``_translate``), а ``ValueError`` на входных данных
  остаётся ``ValueError`` — точно как в SQLite-эталоне.

Владение пулом: ``PgStore`` не создаёт и не закрывает пул — его даёт
оркестратор (``open_pg_bundle``), поэтому ``close()`` здесь мягкий no-op.

Пакет ``app.db.pg`` намеренно без ``__init__.py`` (им владеет A1): модуль
импортируется напрямую — ``from app.db.pg.moderation import PgStore``.
"""

from __future__ import annotations

import functools
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.db.contract.errors import Conflict, ContractError, Unavailable, ValidationFailed
from app.db.contract.models import (
    Chat,
    ChatFilter,
    Event,
    PendingDelete,
    PunishmentRecord,
    SeenUser,
    Warning,
    WhitelistEntry,
    now_ts,
)
from app.db.event_provenance import DeleteTarget, positive_bot_id
from app.db.pg.bot_queue import PgBotQueueStore
from app.db.pg.staff import PgStaffStore
from app.db.schema import CHAT_FILTERS_CRUD, IMMUNITIES_CRUD, PG, Crud, quote
from app.services import counters

#: Колонки строк «как в SQLite» (row-конвенция контракта: те же имена, что у
#: ``SELECT *`` в SQLite-эталоне, поэтому один ``from_row`` читает оба бэкенда).
CHAT_COLUMNS = (
    "chat_id, title, enabled, mode, review_threshold, block_threshold, max_warnings, "
    "mute_duration, ban_duration, log_channel_id, first_message_action, edit_policy, "
    "limit_action, limit_duration, org_id, added_by, created_at, updated_at"
)
WHITELIST_COLUMNS = "chat_id, user_id, added_by, reason, created_at"
WARNING_COLUMNS = (
    "id, chat_id, user_id, moderator_id, rule_id, reason, created_at, expires_at, revoked_at"
)
EVENT_COLUMNS = (
    "id, chat_id, message_id, user_id, verdict, score, action, rule_id, created_at, "
    "findings::text AS findings_json"
)
PENDING_DELETE_COLUMNS = "chat_id, message_id, delete_at"
SEEN_USER_COLUMNS = "chat_id, user_id, username, full_name, first_seen, last_seen, joined_at"
PUNISHMENT_COLUMNS = (
    "id, chat_id, user_id, kind, until, source, moderator_id, reason, event_id, "
    "created_at, revoked_at"
)

#: Поля чата, которые разрешено менять через ``chats.update`` (как в эталоне).
CHAT_FIELDS = frozenset(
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
EVENT_VERDICTS = frozenset({"allow", "review", "block"})
PUNISHMENT_KINDS = frozenset({"mute", "ban", "kick", "warn"})
PUNISHMENT_SOURCES = frozenset({"auto", "manual"})


def _limit(value: int) -> int:
    """Границы LIMIT как в эталоне: 1..500."""
    return max(1, min(int(value), 500))


def _translate(exc: BaseException) -> ContractError | None:
    """Ошибка драйвера -> контрактная (``None`` — не наша, пробрасываем как есть)."""
    if isinstance(exc, (asyncpg.UniqueViolationError, asyncpg.ForeignKeyViolationError)):
        return Conflict(str(exc).strip())
    if isinstance(exc, asyncpg.IntegrityConstraintViolationError):
        # CHECK/NOT NULL: плохое значение пришло снаружи.
        return ValidationFailed(str(exc).strip())
    if isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError)):
        return Unavailable(str(exc).strip())
    return None


def _guarded(method: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Обернуть публичный async-метод фасета переводом ошибок драйвера."""

    @functools.wraps(method)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await method(*args, **kwargs)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
            replacement = _translate(exc)
            if replacement is None:
                raise
            raise replacement from exc

    return wrapper


class _Facet:
    """Общая база фасетов: доступ к пулу через ``PgStore``.

    Все публичные корутины подклассов автоматически оборачиваются ``_guarded``
    (см. ``__init_subclass__``), поэтому в самих методах нет try/except.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name, member in list(vars(cls).items()):
            if name.startswith("_") or not inspect.iscoroutinefunction(member):
                continue
            setattr(cls, name, _guarded(member))

    def __init__(self, store: PgStore) -> None:
        self._store = store


class ChatFacet(_Facet):
    """Чаты и их настройки (``chats``)."""

    async def get(self, chat_id: int) -> Chat | None:
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"SELECT {CHAT_COLUMNS} FROM chats WHERE chat_id = $1", chat_id
            )
        return Chat.from_row(row) if row else None

    async def get_or_create(
        self, chat_id: int, *, title: str | None = None, now: int | None = None
    ) -> Chat:
        """Создать чат или обновить только title/updated_at (настройки не сбрасываются)."""
        timestamp = now_ts(now)
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO chats(chat_id, title, created_at, updated_at)
                VALUES ($1, $2, $3, $3)
                ON CONFLICT (chat_id) DO UPDATE SET
                    title = COALESCE(EXCLUDED.title, chats.title),
                    updated_at = EXCLUDED.updated_at
                RETURNING {CHAT_COLUMNS}
                """,
                chat_id,
                title,
                timestamp,
            )
        assert row is not None  # INSERT ... RETURNING всегда возвращает строку
        return Chat.from_row(row)

    async def update(self, chat_id: int, *, now: int | None = None, **fields: Any) -> Chat | None:
        unknown = set(fields) - CHAT_FIELDS
        if unknown:
            raise ValueError(f"неизвестные поля чата: {sorted(unknown)}")
        if not fields:
            return await self.get(chat_id)

        values: dict[str, Any] = dict(fields)
        if "enabled" in values:
            values["enabled"] = bool(values["enabled"])
        values["updated_at"] = now_ts(now)

        # Имена колонок — только из белого списка CHAT_FIELDS, значения — параметры.
        assignments = ", ".join(
            f"{name} = ${position}" for position, name in enumerate(values, start=2)
        )
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"UPDATE chats SET {assignments} WHERE chat_id = $1 RETURNING {CHAT_COLUMNS}",
                chat_id,
                *values.values(),
            )
        return Chat.from_row(row) if row else None

    async def list_enabled(self) -> list[Chat]:
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"SELECT {CHAT_COLUMNS} FROM chats WHERE enabled ORDER BY chat_id"
            )
        return [Chat.from_row(row) for row in rows]


class FilterFacet(_Facet):
    """Переопределения детекторов по чату (``chat_filters``)."""

    _CRUD = Crud(CHAT_FILTERS_CRUD, dialect=PG)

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
        # options заменяются целиком (не мержатся): пустой словарь — валидное значение.
        statement = self._CRUD.upsert_sql(
            {
                "chat_id": chat_id,
                "detector": detector,
                "enabled": enabled,
                "weight": float(weight),
                "threshold": threshold,
                "options_json": options or {},
            }
        )
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"{statement.sql} RETURNING {self._CRUD.select_columns}", *statement.params
            )
        assert row is not None
        return ChatFilter.from_row(row)

    async def get(self, chat_id: int, detector: str) -> ChatFilter | None:
        statement = self._CRUD.get_sql({"chat_id": chat_id, "detector": detector})
        async with self._store.connection() as conn:
            row = await conn.fetchrow(statement.sql, *statement.params)
        return ChatFilter.from_row(row) if row else None

    async def list(self, chat_id: int) -> list[ChatFilter]:
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"SELECT {self._CRUD.select_columns} FROM {quote(self._CRUD.table.name)}"
                " WHERE chat_id = $1 ORDER BY detector",
                chat_id,
            )
        return [ChatFilter.from_row(row) for row in rows]

    async def delete(self, chat_id: int, detector: str) -> bool:
        statement = self._CRUD.delete_sql({"chat_id": chat_id, "detector": detector})
        async with self._store.connection() as conn:
            row = await conn.fetchval(f"{statement.sql} RETURNING 1", *statement.params)
        return row is not None


class WhitelistFacet(_Facet):
    """Участники, которых бот в чате не наказывает (``whitelist``)."""

    async def add(
        self,
        chat_id: int,
        user_id: int,
        *,
        added_by: int | None = None,
        reason: str = "",
        now: int | None = None,
    ) -> bool:
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                """
                INSERT INTO whitelist(chat_id, user_id, added_by, reason, created_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (chat_id, user_id) DO NOTHING
                RETURNING 1
                """,
                chat_id,
                user_id,
                added_by,
                reason,
                now_ts(now),
            )
        return row is not None

    async def remove(self, chat_id: int, user_id: int) -> bool:
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                "DELETE FROM whitelist WHERE chat_id = $1 AND user_id = $2 RETURNING 1",
                chat_id,
                user_id,
            )
        return row is not None

    async def is_whitelisted(self, chat_id: int, user_id: int) -> bool:
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                "SELECT 1 FROM whitelist WHERE chat_id = $1 AND user_id = $2",
                chat_id,
                user_id,
            )
        return row is not None

    async def list(self, chat_id: int) -> list[WhitelistEntry]:
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"SELECT {WHITELIST_COLUMNS} FROM whitelist WHERE chat_id = $1 ORDER BY user_id",
                chat_id,
            )
        return [WhitelistEntry.from_row(row) for row in rows]


class WarningFacet(_Facet):
    """Журнал страйков (``warnings``), включая истечение и отзыв."""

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
        timestamp = now_ts(now)
        expires_at = None if ttl_seconds is None else timestamp + ttl_seconds
        async with self._store.connection() as conn:
            warning_id = await conn.fetchval(
                """
                INSERT INTO warnings(chat_id, user_id, moderator_id, rule_id, reason,
                                     org_id, created_at, expires_at)
                VALUES ($1, $2, $3, $4, $5,
                        (SELECT org_id FROM chats WHERE chat_id = $1), $6, $7)
                RETURNING id
                """,
                chat_id,
                user_id,
                moderator_id,
                rule_id,
                reason,
                timestamp,
                expires_at,
            )
        assert warning_id is not None
        return int(warning_id)

    async def count_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int:
        async with self._store.connection() as conn:
            total = await conn.fetchval(
                """
                SELECT COUNT(*) FROM warnings
                WHERE chat_id = $1 AND user_id = $2 AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > $3)
                """,
                chat_id,
                user_id,
                now_ts(now),
            )
        return int(total or 0)

    async def list_active(
        self, chat_id: int, user_id: int, *, now: int | None = None, limit: int = 50
    ) -> list[Warning]:
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {WARNING_COLUMNS} FROM warnings
                WHERE chat_id = $1 AND user_id = $2 AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > $3)
                ORDER BY created_at DESC, id DESC
                LIMIT $4
                """,
                chat_id,
                user_id,
                now_ts(now),
                _limit(limit),
            )
        return [Warning.from_row(row) for row in rows]

    async def revoke(self, warning_id: int, *, now: int | None = None) -> bool:
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                """
                UPDATE warnings SET revoked_at = $1
                WHERE id = $2 AND revoked_at IS NULL
                RETURNING 1
                """,
                now_ts(now),
                warning_id,
            )
        return row is not None

    async def revoke_all_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> int:
        """Обнулить счётчик: отозвать все действующие варны (история остаётся)."""
        timestamp = now_ts(now)
        async with self._store.connection() as conn:
            changed = await conn.fetchval(
                """
                WITH revoked AS (
                    UPDATE warnings SET revoked_at = $1
                    WHERE chat_id = $2 AND user_id = $3 AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at > $1)
                    RETURNING 1
                )
                SELECT COUNT(*) FROM revoked
                """,
                timestamp,
                chat_id,
                user_id,
            )
        return int(changed or 0)

    async def purge_expired(self, *, now: int | None = None) -> int:
        async with self._store.connection() as conn:
            deleted = await conn.fetchval(
                """
                WITH purged AS (
                    DELETE FROM warnings
                    WHERE expires_at IS NOT NULL AND expires_at <= $1
                    RETURNING 1
                )
                SELECT COUNT(*) FROM purged
                """,
                now_ts(now),
            )
        return int(deleted or 0)


class EventFacet(_Facet):
    """Журнал модерации (``events``; в PG — партиционирован по месяцам)."""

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
        bot_id: int | None = None,
        now: int | None = None,
    ) -> int:
        if verdict not in EVENT_VERDICTS:
            raise ValueError(f"неизвестный вердикт: {verdict}")
        if not 0 <= score <= 100:
            raise ValueError("score должен быть в диапазоне 0..100")
        if bot_id is not None and positive_bot_id(bot_id) is None:
            raise ValueError("bot_id должен быть положительным целым")
        payload = json.dumps(findings or [], ensure_ascii=False)
        timestamp = now_ts(now)
        # bot_id пишется только когда он есть: baseline-схема без миграции
        # 001_event_bot_id остаётся рабочей (старые тесты/партиции).
        if bot_id is None:
            query = """
                INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                                   findings, action, rule_id, org_id, created_at)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8,
                        (SELECT org_id FROM chats WHERE chat_id = $1), $9)
                RETURNING id, org_id
            """
            params: tuple[Any, ...] = (
                chat_id,
                message_id,
                user_id,
                verdict,
                score,
                payload,
                action,
                rule_id,
                timestamp,
            )
        else:
            query = """
                INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                                   findings, action, rule_id, bot_id, org_id, created_at)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9,
                        (SELECT org_id FROM chats WHERE chat_id = $1), $10)
                RETURNING id, org_id
            """
            params = (
                chat_id,
                message_id,
                user_id,
                verdict,
                score,
                payload,
                action,
                rule_id,
                int(bot_id),
                timestamp,
            )
        # На соединении атомарной жалобы это savepoint, а не отдельный коммит.
        async with self._store.connection() as conn, conn.transaction():
            event = await conn.fetchrow(query, *params)
            assert event is not None
            delta = counters.delta_for_event(verdict, action)
            delta.last_event_at = timestamp
            await counters.bump(conn, chat_id, delta, org_id=event["org_id"], now=timestamp)
            return int(event["id"])

    async def delete_target(
        self, *, created_at: int, event_id: int, org_id: int
    ) -> DeleteTarget | None:
        """Точная цель удаления события в рамках организации.

        Ключ ``(created_at, id)`` — первичный ключ партиционированного
        ``events``; ``org_id`` отсекает чужой тенант. Строки без
        ``bot_id``/``message_id`` не являются целью удаления (исторические
        события и служебные записи), поэтому возвращается ``None``:
        удалять «каким-нибудь» ботом нельзя.
        """
        if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id <= 0:
            raise ValueError("event_id должен быть положительным целым")
        if isinstance(org_id, bool) or not isinstance(org_id, int) or org_id <= 0:
            raise ValueError("org_id должен быть положительным целым")
        if isinstance(created_at, bool) or not isinstance(created_at, int) or created_at < 0:
            raise ValueError("created_at должен быть неотрицательным целым")
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, created_at, org_id, chat_id, message_id, bot_id
                FROM events
                WHERE created_at = $1 AND id = $2 AND org_id = $3
                  AND message_id IS NOT NULL AND bot_id IS NOT NULL
                """,
                created_at,
                event_id,
                org_id,
            )
        if row is None:
            return None
        return DeleteTarget(
            event_id=int(row["id"]),
            created_at=int(row["created_at"]),
            org_id=int(row["org_id"]),
            chat_id=int(row["chat_id"]),
            message_id=int(row["message_id"]),
            bot_id=int(row["bot_id"]),
        )

    async def get(self, event_id: int) -> Event | None:
        async with self._store.connection() as conn:
            row = await conn.fetchrow(f"SELECT {EVENT_COLUMNS} FROM events WHERE id = $1", event_id)
        return Event.from_row(row) if row else None

    async def mark_action(self, event_id: int, action: str) -> bool:
        """Атомарно пометить событие решением админа (``manual:*``), ровно один раз."""
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                """
                UPDATE events SET action = $1
                WHERE id = $2 AND action NOT LIKE 'manual:%'
                RETURNING 1
                """,
                f"manual:{action}",
                event_id,
            )
        return row is not None

    async def recent(self, *, chat_id: int | None = None, limit: int = 50) -> list[Event]:
        query = f"SELECT {EVENT_COLUMNS} FROM events"
        params: list[Any] = []
        if chat_id is not None:
            params.append(chat_id)
            query += " WHERE chat_id = $1"
        params.append(_limit(limit))
        query += f" ORDER BY created_at DESC, id DESC LIMIT ${len(params)}"
        async with self._store.connection() as conn:
            rows = await conn.fetch(query, *params)
        return [Event.from_row(row) for row in rows]


class SettingsFacet(_Facet):
    """Глобальные настройки ключ/значение (``settings``)."""

    async def get(self, key: str, default: str | None = None) -> str | None:
        async with self._store.connection() as conn:
            value = await conn.fetchval("SELECT value FROM settings WHERE key = $1", key)
        return default if value is None else str(value)

    async def set(self, key: str, value: str, *, now: int | None = None) -> None:
        async with self._store.connection() as conn:
            await conn.execute(
                """
                INSERT INTO settings(key, value, updated_at) VALUES ($1, $2, $3)
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = EXCLUDED.updated_at
                """,
                key,
                str(value),
                now_ts(now),
            )

    async def all(self) -> dict[str, str]:
        async with self._store.connection() as conn:
            rows = await conn.fetch("SELECT key, value FROM settings ORDER BY key")
        return {row["key"]: row["value"] for row in rows}


class PendingDeleteFacet(_Facet):
    """Очередь отложенных удалений сервисных сообщений (``pending_deletes``)."""

    async def add(
        self, chat_id: int, message_id: int, delete_at: int, *, now: int | None = None
    ) -> None:
        """Запланировать удаление; повторная запись обновляет срок."""
        async with self._store.connection() as conn:
            await conn.execute(
                """
                INSERT INTO pending_deletes(chat_id, message_id, delete_at, created_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (chat_id, message_id) DO UPDATE SET delete_at = EXCLUDED.delete_at
                """,
                chat_id,
                message_id,
                int(delete_at),
                now_ts(now),
            )

    async def remove(self, chat_id: int, message_id: int) -> bool:
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                """
                DELETE FROM pending_deletes
                WHERE chat_id = $1 AND message_id = $2
                RETURNING 1
                """,
                chat_id,
                message_id,
            )
        return row is not None

    async def list_all(self) -> list[PendingDelete]:
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {PENDING_DELETE_COLUMNS} FROM pending_deletes
                ORDER BY delete_at, id
                """
            )
        return [PendingDelete.from_row(row) for row in rows]

    async def list_due(self, *, now: int | None = None) -> list[PendingDelete]:
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {PENDING_DELETE_COLUMNS} FROM pending_deletes
                WHERE delete_at <= $1 ORDER BY delete_at, id
                """,
                now_ts(now),
            )
        return [PendingDelete.from_row(row) for row in rows]


class SeenUserFacet(_Facet):
    """Кого бот видел в чате: поиск по @нику и время вступления (``seen_users``)."""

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
        """Запомнить или обновить участника; ``True`` — первая встреча в чате.

        Поведение эталона сохранено дословно: ``username`` перезаписывается
        (``None`` затирает прошлый ник), ``full_name`` и ``last_seen`` тоже,
        ``first_seen`` не меняется, ``joined_at`` берётся из последнего входа
        (``COALESCE``, чтобы обычное сообщение его не обнуляло). Уникальность
        ника в чате поддерживается руками: ник мог перейти к другому человеку.
        """
        timestamp = now_ts(now)
        name = (username or "").lstrip("@") or None
        async with self._store.connection() as conn:
            first_seen = await conn.fetchval(
                """
                INSERT INTO seen_users(chat_id, user_id, username, full_name,
                                       first_seen, last_seen, joined_at)
                VALUES ($1, $2, $3, $4, $5, $5, $6)
                ON CONFLICT (chat_id, user_id) DO UPDATE SET
                    username = EXCLUDED.username,
                    full_name = EXCLUDED.full_name,
                    last_seen = EXCLUDED.last_seen,
                    joined_at = COALESCE(EXCLUDED.joined_at, seen_users.joined_at)
                RETURNING first_seen
                """,
                chat_id,
                user_id,
                name,
                full_name,
                timestamp,
                timestamp if joined else None,
            )
            is_new = first_seen is not None and int(first_seen) == timestamp
            if name is not None:
                # Ник мог перейти к другому человеку: у прежнего владельца он устарел.
                await conn.execute(
                    """
                    UPDATE seen_users SET username = NULL
                    WHERE chat_id = $1 AND user_id <> $2 AND lower(username) = lower($3)
                    """,
                    chat_id,
                    user_id,
                    name,
                )
        return is_new

    async def get(self, chat_id: int, user_id: int) -> SeenUser | None:
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {SEEN_USER_COLUMNS} FROM seen_users
                WHERE chat_id = $1 AND user_id = $2
                """,
                chat_id,
                user_id,
            )
        return SeenUser.from_row(row) if row else None

    async def find_by_username(self, chat_id: int, username: str) -> SeenUser | None:
        """Участник чата по нику без учёта регистра и ``@``; самый свежий из совпавших."""
        name = username.lstrip("@")
        if not name:
            return None
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT {SEEN_USER_COLUMNS} FROM seen_users
                WHERE chat_id = $1 AND lower(username) = lower($2)
                ORDER BY last_seen DESC
                LIMIT 1
                """,
                chat_id,
                name,
            )
        return SeenUser.from_row(row) if row else None


class PunishmentFacet(_Facet):
    """Журнал наказаний: автоматических (конвейер) и ручных (команды)."""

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
        if kind not in PUNISHMENT_KINDS:
            raise ValueError(f"неизвестный вид наказания: {kind}")
        if source not in PUNISHMENT_SOURCES:
            raise ValueError(f"неизвестный источник наказания: {source}")
        async with self._store.connection() as conn:
            punishment_id = await conn.fetchval(
                """
                INSERT INTO punishments(chat_id, user_id, kind, until, source, moderator_id,
                                        reason, event_id, org_id, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8,
                        (SELECT org_id FROM chats WHERE chat_id = $1), $9)
                RETURNING id
                """,
                chat_id,
                user_id,
                kind,
                until,
                source,
                moderator_id,
                reason,
                event_id,
                now_ts(now),
            )
        assert punishment_id is not None
        return int(punishment_id)

    async def get(self, punishment_id: int) -> PunishmentRecord | None:
        async with self._store.connection() as conn:
            row = await conn.fetchrow(
                f"SELECT {PUNISHMENT_COLUMNS} FROM punishments WHERE id = $1",
                punishment_id,
            )
        return PunishmentRecord.from_row(row) if row else None

    async def list_for_user(
        self, chat_id: int, user_id: int, *, limit: int = 50
    ) -> list[PunishmentRecord]:
        """История наказаний участника, сначала новые."""
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {PUNISHMENT_COLUMNS} FROM punishments
                WHERE chat_id = $1 AND user_id = $2
                ORDER BY created_at DESC, id DESC
                LIMIT $3
                """,
                chat_id,
                user_id,
                _limit(limit),
            )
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
        async with self._store.connection() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {PUNISHMENT_COLUMNS} FROM punishments
                WHERE chat_id = $1 AND user_id = $2 AND kind = ANY($3::text[])
                  AND revoked_at IS NULL AND (until IS NULL OR until > $4)
                ORDER BY created_at DESC, id DESC
                """,
                chat_id,
                user_id,
                list(kinds),
                now_ts(now),
            )
        return [PunishmentRecord.from_row(row) for row in rows]

    async def revoke(self, punishment_id: int, *, now: int | None = None) -> bool:
        """Снять одно наказание по id (активный mute от снятия ban не страдает)."""
        async with self._store.connection() as conn:
            row = await conn.fetchval(
                """
                UPDATE punishments SET revoked_at = $1
                WHERE id = $2 AND revoked_at IS NULL
                RETURNING 1
                """,
                now_ts(now),
                punishment_id,
            )
        return row is not None

    async def revoke_active(
        self,
        chat_id: int,
        user_id: int,
        kinds: tuple[str, ...],
        *,
        now: int | None = None,
    ) -> int:
        """Снять все действующие наказания видов ``kinds`` (unmute/unban/unwarn)."""
        timestamp = now_ts(now)
        async with self._store.connection() as conn:
            changed = await conn.fetchval(
                """
                WITH revoked AS (
                    UPDATE punishments SET revoked_at = $1
                    WHERE chat_id = $2 AND user_id = $3 AND kind = ANY($4::text[])
                      AND revoked_at IS NULL AND (until IS NULL OR until > $1)
                    RETURNING 1
                )
                SELECT COUNT(*) FROM revoked
                """,
                timestamp,
                chat_id,
                user_id,
                list(kinds),
            )
        return int(changed or 0)


#: Сборщик SQL пилота: только текст, исполнение — методами фасета.
_IMMUNITY_CRUD = Crud(IMMUNITIES_CRUD, dialect=PG)


class ImmunityFacet(_Facet):
    """Временный иммунитет участника: пока ``until > now``, модерация не трогает.

    SQL собирается из манифеста ``app.db.schema`` (диалект ``PG``); параметры,
    ``RETURNING`` и ``COUNT`` остаются здесь — исполнение прямым ``asyncpg``,
    без общего адаптера.
    """

    async def grant(
        self,
        chat_id: int,
        user_id: int,
        *,
        until: int,
        granted_by: int | None = None,
        now: int | None = None,
    ) -> None:
        """Выдать иммунитет до ``until``; повторная выдача продлевает тот же ряд.

        Заодно чистит протухшие записи (как эталон), поэтому отдельный фоновый
        процесс не нужен.
        """
        timestamp = now_ts(now)
        purge = _IMMUNITY_CRUD.purge_sql("until", cutoff=timestamp)
        upsert = _IMMUNITY_CRUD.upsert_sql(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "until": int(until),
                "granted_by": granted_by,
            },
            now=timestamp,
        )
        async with self._store.connection() as conn, conn.transaction():
            await conn.execute(purge.sql, *purge.params)
            await conn.execute(upsert.sql, *upsert.params)

    async def until(self, chat_id: int, user_id: int, *, now: int | None = None) -> int | None:
        """Момент окончания иммунитета; ``None``, если его нет или он истёк."""
        timestamp = now_ts(now)
        statement = _IMMUNITY_CRUD.get_sql({"chat_id": chat_id, "user_id": user_id})
        async with self._store.connection() as conn:
            row = await conn.fetchrow(statement.sql, *statement.params)
        if row is None:
            return None
        value = int(row["until"])
        return value if value > timestamp else None

    async def is_active(self, chat_id: int, user_id: int, *, now: int | None = None) -> bool:
        return await self.until(chat_id, user_id, now=now) is not None

    async def revoke(self, chat_id: int, user_id: int) -> bool:
        statement = _IMMUNITY_CRUD.delete_sql({"chat_id": chat_id, "user_id": user_id})
        async with self._store.connection() as conn:
            row = await conn.fetchval(f"{statement.sql} RETURNING 1", *statement.params)
        return row is not None

    async def purge_expired(self, *, now: int | None = None) -> int:
        statement = _IMMUNITY_CRUD.purge_sql("until", cutoff=now_ts(now))
        async with self._store.connection() as conn:
            deleted = await conn.fetchval(
                f"WITH purged AS ({statement.sql} RETURNING 1) SELECT COUNT(*) FROM purged",
                *statement.params,
            )
        return int(deleted or 0)


class PgStore:
    """``Store`` из контракта поверх пула ``asyncpg``.

    Конструктор принимает пул (``asyncpg.Pool``) — владелец пула оркестратор.
    Для удобства тестов принимается и одно соединение (``asyncpg.Connection``):
    тогда фасеты работают прямо в нём.
    """

    def __init__(self, pool: Any) -> None:
        self.pool = pool
        self.chats = ChatFacet(self)
        self.filters = FilterFacet(self)
        self.whitelist = WhitelistFacet(self)
        self.warnings = WarningFacet(self)
        self.events = EventFacet(self)
        self.settings = SettingsFacet(self)
        self.pending_deletes = PendingDeleteFacet(self)
        self.seen_users = SeenUserFacet(self)
        self.punishments = PunishmentFacet(self)
        self.immunities = ImmunityFacet(self)
        self.staff = PgStaffStore(pool)

    @property
    def queue_store(self) -> PgBotQueueStore:
        return PgBotQueueStore(self.pool)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        """Соединение из пула на время запроса (или переданное напрямую)."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    async def ping(self) -> bool:
        """Дешёвая проверка живости; ``False`` вместо исключения."""
        try:
            async with self.connection() as conn:
                await conn.fetchval("SELECT 1")
        except Exception:  # noqa: BLE001 - проба живости не имеет права падать
            return False
        return True

    async def close(self) -> None:
        """Мягкое закрытие: пулом владеет оркестратор, поэтому это no-op.

        Нужен, потому что ``StoreBundle.close()`` вызывает ``store.close()``:
        закрывать пул здесь нельзя, иначе переиспользование стора сломается.
        """
        return None


__all__ = ["PgStore"]
