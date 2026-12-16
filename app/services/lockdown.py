"""Закрытие чата (/ro, /rooff) и режим атаки (/kickall, /kickalloff).

Состояние живёт в таблице ``lockdowns`` (миграция 007): после перезапуска
бота чат не остаётся закрытым «навсегда» — /rooff всегда может его открыть,
а просроченные режимы снимаются при старте (``expire_due``) и при каждом
вступлении участника.

Права чата до закрытия сохраняются в БД *до* вызова Telegram: если процесс
упадёт сразу после закрытия, /rooff всё равно вернёт их точно. Нет
сохранённых прав — возвращаются ``DEFAULT_PERMISSIONS``.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable
from weakref import WeakValueDictionary

import aiosqlite
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatPermissions
from asyncpg import InterfaceError, PostgresError

from app.db.contract.errors import ContractError
from app.db.contract.protocol import EventStore
from app.db.repositories import EventRepository
from app.texts import lockdown as texts

logger = logging.getLogger(__name__)

RO = "ro"
RAID = "raid"
DEFAULT_RAID_SECONDS = 3600
ADMIN_STATUSES = frozenset({"creator", "administrator"})

# Общие для команд, startup и фоновой задачи в одном event loop. Не держим
# блокировки без владельца/ожидающих, и не занимаем DB-соединение на время Telegram.
_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, int, str], asyncio.Lock] = (
    WeakValueDictionary()
)


def _lock(chat_id: int, kind: str) -> asyncio.Lock:
    key = (asyncio.get_running_loop(), chat_id, kind)
    lock = _locks.get(key)
    if lock is None:
        _locks[key] = lock = asyncio.Lock()
    return lock


# «Ничего нельзя»: пишут только администраторы.
LOCKED_PERMISSIONS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
    can_change_info=False,
    can_invite_users=False,
    can_pin_messages=False,
    can_manage_topics=False,
)

# Разумные права, если сохранённых нет: писать и приглашать, но не менять чат.
DEFAULT_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
    can_change_info=False,
    can_invite_users=True,
    can_pin_messages=False,
    can_manage_topics=False,
)


@dataclass(frozen=True, slots=True)
class Lockdown:
    chat_id: int
    kind: str
    until: int | None
    permissions_json: str | None
    kicked: int
    created_by: int | None
    created_at: int

    def expired(self, now: int) -> bool:
        return self.until is not None and self.until <= now


@runtime_checkable
class LockdownStore(Protocol):
    """Нейтральный порт хранения режимов чата (таблица ``lockdowns``).

    SQL-диалект (SQLite ``?`` /
    PostgreSQL ``$n``) и тип соединения скрыты за реализацией. Контракт
    одинаков для обоих бэкендов:

    * ``get``/``due`` отдают DTO :class:`Lockdown`, где ``permissions_json`` —
      JSON-строка (семантика важна, а не байт-в-байт форматирование: PG-``jsonb``
      нормализует пробелы и порядок ключей);
    * ``put`` при повторе меняет только срок (``until``), сохраняя прежние
    ``permissions_json``/``created_by``/``created_at``;
    * ``extend`` не вставляет отсутствующую строку;
    * ``remove_due`` удаляет и возвращает просроченную строку, только если
      срок и время создания совпадают со снимком;
    * ``now`` всегда передаётся аргументом — ``time.time()`` внутри не вызывается.

    Порт намеренно не описывает транзакции: каждая операция самодостаточна и
    не держит соединение, пока сервис ходит в сеть Telegram.
    """

    async def get(self, chat_id: int, kind: str) -> Lockdown | None: ...

    async def put(
        self,
        chat_id: int,
        kind: str,
        *,
        until: int | None,
        now: int,
        permissions_json: str | None = None,
        created_by: int | None = None,
    ) -> None: ...

    async def remove(self, chat_id: int, kind: str) -> bool: ...

    async def extend(self, chat_id: int, kind: str, until: int) -> bool: ...

    async def remove_due(self, state: Lockdown, now: int) -> Lockdown | None: ...

    async def add_kicked(self, chat_id: int) -> int: ...

    async def due(self, now: int) -> list[Lockdown]: ...


class SqliteLockdownStore:
    """SQLite-реализация порта: таблица ``lockdowns``, одна строка на (чат, вид)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int, kind: str) -> Lockdown | None:
        async with self.conn.execute(
            "SELECT chat_id, kind, until, permissions_json, kicked, created_by, created_at "
            "FROM lockdowns WHERE platform = 'telegram' AND chat_id = ? AND kind = ?",
            (chat_id, kind),
        ) as cur:
            row = await cur.fetchone()
        return Lockdown(*tuple(row)) if row is not None else None

    async def put(
        self,
        chat_id: int,
        kind: str,
        *,
        until: int | None,
        now: int,
        permissions_json: str | None = None,
        created_by: int | None = None,
    ) -> None:
        """Включить режим; повторное включение меняет только срок."""
        await self.conn.execute(
            """
            INSERT INTO lockdowns(platform, chat_id, kind, until, permissions_json, kicked,
                                  created_by, created_at)
            VALUES ('telegram', ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(platform, chat_id, kind) DO UPDATE SET until = excluded.until
            """,
            (chat_id, kind, until, permissions_json, created_by, now),
        )
        await self.conn.commit()

    async def remove(self, chat_id: int, kind: str) -> bool:
        async with self.conn.execute(
            "DELETE FROM lockdowns WHERE platform = 'telegram' AND chat_id = ? AND kind = ?",
            (chat_id, kind),
        ) as cur:
            removed = cur.rowcount > 0
        await self.conn.commit()
        return removed

    async def extend(self, chat_id: int, kind: str, until: int) -> bool:
        async with self.conn.execute(
            "UPDATE lockdowns SET until = ? "
            "WHERE platform = 'telegram' AND chat_id = ? AND kind = ?",
            (until, chat_id, kind),
        ) as cur:
            updated = cur.rowcount > 0
        await self.conn.commit()
        return updated

    async def remove_due(self, state: Lockdown, now: int) -> Lockdown | None:
        async with self.conn.execute(
            "DELETE FROM lockdowns WHERE platform = 'telegram' AND chat_id = ? AND kind = ? "
            "AND created_at = ? AND until = ? AND until <= ? "
            "RETURNING chat_id, kind, until, permissions_json, kicked, created_by, created_at",
            (state.chat_id, state.kind, state.created_at, state.until, now),
        ) as cur:
            row = await cur.fetchone()
        await self.conn.commit()
        return Lockdown(*tuple(row)) if row is not None else None

    async def add_kicked(self, chat_id: int) -> int:
        await self.conn.execute(
            "UPDATE lockdowns SET kicked = kicked + 1 "
            "WHERE platform = 'telegram' AND chat_id = ? AND kind = ?",
            (chat_id, RAID),
        )
        await self.conn.commit()
        row = await self.get(chat_id, RAID)
        return row.kicked if row is not None else 0

    async def due(self, now: int) -> list[Lockdown]:
        async with self.conn.execute(
            "SELECT chat_id, kind, until, permissions_json, kicked, created_by, created_at "
            "FROM lockdowns WHERE platform = 'telegram' AND until IS NOT NULL AND until <= ?",
            (now,),
        ) as cur:
            rows = await cur.fetchall()
        return [Lockdown(*tuple(row)) for row in rows]


#: Прежнее имя класса: тесты и внешний код продолжают импортировать
#: ``LockdownRepository`` — это та же SQLite-реализация порта.
LockdownRepository = SqliteLockdownStore


def format_until(until: int) -> str:
    return datetime.fromtimestamp(until, tz=UTC).strftime("%d.%m %H:%M UTC")


def _error_text(exc: Exception) -> str:
    return html.escape(getattr(exc, "message", None) or str(exc))


@dataclass(frozen=True, slots=True)
class JoinResult:
    """Итог вступления в режиме атаки: kicked — исключён, text — уведомление."""

    kicked: bool
    text: str | None = None
    expired_text: str | None = None


class LockdownService:
    def __init__(
        self,
        bot: Any,
        store: LockdownStore | aiosqlite.Connection,
        *,
        clock: Callable[[], float] = time.time,
        events: EventStore | None = None,
    ) -> None:
        """Порты состояния и журнала; для старых вызовов принимаем SQLite-соединение."""
        self.bot = bot
        self.clock = clock
        if isinstance(store, aiosqlite.Connection):
            self.repo: LockdownStore = SqliteLockdownStore(store)
            self.events: EventStore | None = (
                events if events is not None else EventRepository(store)
            )
        else:
            self.repo = store
            self.events = events

    def _now(self) -> int:
        return int(self.clock())

    async def _journal(self, chat_id: int, kind: str, user_id: int | None, **extra: Any) -> None:
        if self.events is None:
            logger.debug("журнал lockdown недоступен: пропускаю %s в чате %s", kind, chat_id)
            return
        try:
            await self.events.add(
                chat_id,
                verdict="block",
                user_id=user_id,
                findings=[
                    {
                        "rule_id": f"lockdown_{kind}",
                        "title": f"режим чата: {kind}",
                        "category": "LOCKDOWN",
                        "severity": "INFO",
                        "score": 0,
                        **extra,
                    }
                ],
                action=f"lockdown:{kind}",
                now=self._now(),
            )
        except (aiosqlite.Error, ContractError, PostgresError, InterfaceError, OSError):
            logger.exception("не удалось записать событие %s в чате %s", kind, chat_id)

    # --- /ro и /rooff ------------------------------------------------------

    async def close_chat(
        self, chat_id: int, *, moderator_id: int | None, duration: int | None = None
    ) -> str:
        async with _lock(chat_id, RO):
            return await self._close_chat(chat_id, moderator_id=moderator_id, duration=duration)

    async def _close_chat(
        self, chat_id: int, *, moderator_id: int | None, duration: int | None
    ) -> str:
        now = self._now()
        until = now + duration if duration else None
        existing = await self.repo.get(chat_id, RO)
        if existing is not None:
            if until is None:
                return texts.RO_ALREADY
            if await self.repo.extend(chat_id, RO, until):
                return texts.RO_ON_UNTIL.format(until=format_until(until))
            # Строку уже снял другой исполнитель; закрываем чат заново, с Telegram.
        try:
            chat = await self.bot.get_chat(chat_id)
            permissions = getattr(chat, "permissions", None)
        except TelegramAPIError as exc:
            return texts.RO_FAILED.format(error=_error_text(exc))
        saved = (
            permissions.model_dump_json(exclude_none=True)
            if isinstance(permissions, ChatPermissions)
            else None
        )
        # Сначала БД, потом Telegram: так права не потеряются при падении.
        await self.repo.put(
            chat_id, RO, until=until, now=now, permissions_json=saved, created_by=moderator_id
        )
        try:
            await self.bot.set_chat_permissions(
                chat_id, LOCKED_PERMISSIONS, use_independent_chat_permissions=True
            )
        except TelegramAPIError as exc:
            await self.repo.remove(chat_id, RO)
            return texts.RO_FAILED.format(error=_error_text(exc))
        await self._journal(chat_id, "ro", moderator_id, until=until)
        if until is not None:
            return texts.RO_ON_UNTIL.format(until=format_until(until))
        return texts.RO_ON

    async def open_chat(self, chat_id: int, *, moderator_id: int | None) -> str:
        """Вернуть сохранённые права; без записи в БД — права по умолчанию."""
        async with _lock(chat_id, RO):
            state = await self.repo.get(chat_id, RO)
            text = await self._open_chat(chat_id, state, moderator_id=moderator_id)
            assert text is not None
            return text

    async def _open_chat(
        self,
        chat_id: int,
        state: Lockdown | None,
        *,
        moderator_id: int | None,
        expiry_cutoff: int | None = None,
    ) -> str | None:
        permissions = DEFAULT_PERMISSIONS
        if state is not None and state.permissions_json:
            try:
                permissions = ChatPermissions.model_validate_json(state.permissions_json)
            except ValueError:
                logger.warning("испорченные права чата %s в БД, ставлю по умолчанию", chat_id)
        try:
            await self.bot.set_chat_permissions(
                chat_id, permissions, use_independent_chat_permissions=True
            )
        except TelegramAPIError as exc:
            return texts.RO_FAILED.format(error=_error_text(exc))
        expired = expiry_cutoff is not None
        if expiry_cutoff is not None:
            assert state is not None
            # CAS защищает строку, но не откатывает уже выполненный запрос
            # Telegram, если другой процесс продлил режим во время запроса.
            if await self.repo.remove_due(state, expiry_cutoff) is None:
                logger.warning("права чата %s восстановлены, но срок RO уже изменился", chat_id)
                return None
        else:
            await self.repo.remove(chat_id, RO)
        await self._journal(chat_id, "rooff", moderator_id, expired=expired)
        if expired:
            return texts.RO_EXPIRED
        if state is None or not state.permissions_json:
            return texts.RO_OFF_DEFAULT
        return texts.RO_OFF

    # --- /kickall и /kickalloff ---------------------------------------------

    async def start_raid(
        self, chat_id: int, *, moderator_id: int | None, duration: int = DEFAULT_RAID_SECONDS
    ) -> str:
        async with _lock(chat_id, RAID):
            return await self._start_raid(chat_id, moderator_id=moderator_id, duration=duration)

    async def _start_raid(self, chat_id: int, *, moderator_id: int | None, duration: int) -> str:
        now = self._now()
        until = now + duration
        while (existing := await self.repo.get(chat_id, RAID)) is not None:
            if existing.expired(now):
                if await self.repo.remove_due(existing, now) is not None:
                    break
            elif await self.repo.extend(chat_id, RAID, until):
                return texts.RAID_EXTENDED.format(until=format_until(until))
        await self.repo.put(chat_id, RAID, until=until, now=now, created_by=moderator_id)
        await self._journal(chat_id, "raid", moderator_id, until=until)
        return texts.RAID_ON.format(until=format_until(until))

    async def stop_raid(self, chat_id: int, *, moderator_id: int | None) -> str:
        async with _lock(chat_id, RAID):
            state = await self.repo.get(chat_id, RAID)
            if state is None:
                return texts.RAID_NOT_ACTIVE
            await self.repo.remove(chat_id, RAID)
            return await self._raid_off(state, moderator_id=moderator_id, expired=False)

    async def _raid_off(
        self,
        state: Lockdown,
        *,
        moderator_id: int | None,
        expired: bool,
    ) -> str:
        chat_id = state.chat_id
        await self._journal(chat_id, "raidoff", moderator_id, kicked=state.kicked, expired=expired)
        template = texts.RAID_EXPIRED if expired else texts.RAID_OFF
        return template.format(kicked=state.kicked)

    async def _is_admin(self, chat_id: int, user_id: int) -> bool:
        try:
            member = await self.bot.get_chat_member(chat_id, user_id)
        except TelegramAPIError:
            return False
        return getattr(member, "status", None) in ADMIN_STATUSES

    async def on_join(
        self,
        chat_id: int,
        user: Any,
        *,
        added_by: int | None = None,
        new_status: str | None = None,
    ) -> JoinResult:
        """Новый участник: исключить, если включён режим атаки и он не защищён.

        Не трогаем: админов (в том числе ботов, назначенных админами) и тех,
        кого добавил админ чата (``added_by`` — автор действия, не сам участник).
        """
        async with _lock(chat_id, RAID):
            return await self._on_join(chat_id, user, added_by=added_by, new_status=new_status)

    async def _on_join(
        self, chat_id: int, user: Any, *, added_by: int | None, new_status: str | None
    ) -> JoinResult:
        state = await self.repo.get(chat_id, RAID)
        if state is None:
            return JoinResult(kicked=False)
        now = self._now()
        if state.expired(now):
            removed = await self.repo.remove_due(state, now)
            if removed is not None:
                text = await self._raid_off(removed, moderator_id=None, expired=True)
                return JoinResult(kicked=False, expired_text=text)
            # CAS мог проиграть продлению в другом процессе: учитываем режим,
            # который действует сейчас, а не пропускаем вступившего по старому снимку.
            state = await self.repo.get(chat_id, RAID)
            if state is None or state.expired(now):
                return JoinResult(kicked=False)
        user_id = user.id
        if new_status in ADMIN_STATUSES or await self._is_admin(chat_id, user_id):
            return JoinResult(kicked=False)
        if added_by is not None and added_by != user_id and await self._is_admin(chat_id, added_by):
            return JoinResult(kicked=False)
        try:
            await self.bot.ban_chat_member(chat_id, user_id)
            # Снимаем бан сразу: это кик, человек сможет вернуться после атаки.
            await self.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        except TelegramAPIError as exc:
            logger.info("режим атаки: не удалось исключить %s в %s: %s", user_id, chat_id, exc)
            return JoinResult(kicked=False)
        kicked = await self.repo.add_kicked(chat_id)
        await self._journal(chat_id, "raidkick", user_id, kicked=kicked)
        name = html.escape(getattr(user, "full_name", None) or str(user_id))
        return JoinResult(kicked=True, text=texts.RAID_KICKED.format(user=name, kicked=kicked))

    async def expire_due(self) -> list[tuple[int, str]]:
        """Снять только просроченные режимы; с Telegram атомарности между процессами нет."""
        now = self._now()
        results: list[tuple[int, str]] = []
        for state in await self.repo.due(now):
            async with _lock(state.chat_id, state.kind):
                if state.kind == RO:
                    fresh = await self.repo.get(state.chat_id, RO)
                    if fresh != state or not state.expired(now):
                        continue
                    text = await self._open_chat(
                        state.chat_id, state, moderator_id=None, expiry_cutoff=now
                    )
                else:
                    removed = await self.repo.remove_due(state, now)
                    text = (
                        await self._raid_off(removed, moderator_id=None, expired=True)
                        if removed is not None
                        else None
                    )
            if text is not None:
                results.append((state.chat_id, text))
        return results
