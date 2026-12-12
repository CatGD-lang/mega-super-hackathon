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

import html
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import aiosqlite
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatPermissions

from app.db.repositories import EventRepository
from app.texts import lockdown as texts

logger = logging.getLogger(__name__)

RO = "ro"
RAID = "raid"
DEFAULT_RAID_SECONDS = 3600
ADMIN_STATUSES = frozenset({"creator", "administrator"})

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

    Только эти пять операций нужны сервису; SQL-диалект (SQLite ``?`` /
    PostgreSQL ``$n``) и тип соединения скрыты за реализацией. Контракт
    одинаков для обоих бэкендов:

    * ``get``/``due`` отдают DTO :class:`Lockdown`, где ``permissions_json`` —
      JSON-строка (семантика важна, а не байт-в-байт форматирование: PG-``jsonb``
      нормализует пробелы и порядок ключей);
    * ``put`` при повторе меняет только срок (``until``), сохраняя прежние
      ``permissions_json``/``created_by``/``created_at``;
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

    async def add_kicked(self, chat_id: int) -> int: ...

    async def due(self, now: int) -> list[Lockdown]: ...


class SqliteLockdownStore:
    """SQLite-реализация порта: таблица ``lockdowns``, одна строка на (чат, вид)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int, kind: str) -> Lockdown | None:
        async with self.conn.execute(
            "SELECT chat_id, kind, until, permissions_json, kicked, created_by, created_at "
            "FROM lockdowns WHERE chat_id = ? AND kind = ?",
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
            INSERT INTO lockdowns(chat_id, kind, until, permissions_json, kicked,
                                  created_by, created_at)
            VALUES (?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(chat_id, kind) DO UPDATE SET until = excluded.until
            """,
            (chat_id, kind, until, permissions_json, created_by, now),
        )
        await self.conn.commit()

    async def remove(self, chat_id: int, kind: str) -> bool:
        async with self.conn.execute(
            "DELETE FROM lockdowns WHERE chat_id = ? AND kind = ?", (chat_id, kind)
        ) as cur:
            removed = cur.rowcount > 0
        await self.conn.commit()
        return removed

    async def add_kicked(self, chat_id: int) -> int:
        await self.conn.execute(
            "UPDATE lockdowns SET kicked = kicked + 1 WHERE chat_id = ? AND kind = ?",
            (chat_id, RAID),
        )
        await self.conn.commit()
        row = await self.get(chat_id, RAID)
        return row.kicked if row is not None else 0

    async def due(self, now: int) -> list[Lockdown]:
        async with self.conn.execute(
            "SELECT chat_id, kind, until, permissions_json, kicked, created_by, created_at "
            "FROM lockdowns WHERE until IS NOT NULL AND until <= ?",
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
        events: EventRepository | None = None,
    ) -> None:
        """``store`` — либо готовый порт ``LockdownStore`` (например,
        ``PgLockdownStore``), либо живое SQLite-соединение (обратная
        совместимость: боевые хендлеры передают ``db`` как раньше).
        ``events`` нужен только для PG-пути: журнал пока не входит в порт, и
        при соединении он строится сам."""
        self.bot = bot
        self.clock = clock
        if isinstance(store, aiosqlite.Connection):
            self.repo: LockdownStore = SqliteLockdownStore(store)
            self.events: EventRepository | None = EventRepository(store)
        else:
            self.repo = store
            self.events = events

    def _now(self) -> int:
        return int(self.clock())

    async def _journal(self, chat_id: int, kind: str, user_id: int | None, **extra: Any) -> None:
        if self.events is None:
            # PG-путь без подключённого журнала: основную операцию не ломаем.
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
        except aiosqlite.Error:
            logger.exception("не удалось записать событие %s в чате %s", kind, chat_id)

    # --- /ro и /rooff ------------------------------------------------------

    async def close_chat(
        self, chat_id: int, *, moderator_id: int | None, duration: int | None = None
    ) -> str:
        now = self._now()
        until = now + duration if duration else None
        existing = await self.repo.get(chat_id, RO)
        if existing is not None:
            if until is not None:
                await self.repo.put(chat_id, RO, until=until, now=now)
                return texts.RO_ON_UNTIL.format(until=format_until(until))
            return texts.RO_ALREADY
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

    async def open_chat(
        self, chat_id: int, *, moderator_id: int | None, expired: bool = False
    ) -> str:
        """Вернуть сохранённые права; без записи в БД — права по умолчанию."""
        state = await self.repo.get(chat_id, RO)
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
        now = self._now()
        until = now + duration
        existing = await self.repo.get(chat_id, RAID)
        if existing is not None and not existing.expired(now):
            await self.repo.put(chat_id, RAID, until=until, now=now)
            return texts.RAID_EXTENDED.format(until=format_until(until))
        if existing is not None:
            await self.repo.remove(chat_id, RAID)
        await self.repo.put(chat_id, RAID, until=until, now=now, created_by=moderator_id)
        await self._journal(chat_id, "raid", moderator_id, until=until)
        return texts.RAID_ON.format(until=format_until(until))

    async def stop_raid(
        self, chat_id: int, *, moderator_id: int | None, expired: bool = False
    ) -> str:
        state = await self.repo.get(chat_id, RAID)
        if state is None:
            return texts.RAID_NOT_ACTIVE
        await self.repo.remove(chat_id, RAID)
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
        state = await self.repo.get(chat_id, RAID)
        if state is None:
            return JoinResult(kicked=False)
        if state.expired(self._now()):
            text = await self.stop_raid(chat_id, moderator_id=None, expired=True)
            return JoinResult(kicked=False, expired_text=text)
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
        """Снять просроченные режимы (при старте): ro — открыть чат, raid — выключить.

        Между чтением ``due`` и действием режим могли продлить (``put``) или
        снять. Перечитываем строку перед действием: если срок уже сдвинут вперёд
        или записи нет — не трогаем (иначе снесли бы свежий lockdown). Полностью
        атомарно с вызовом Telegram это невозможно без смены контракта
        (условное снятие по снимку ``until``) — остаточное окно см. в отчёте.
        """
        now = self._now()
        results: list[tuple[int, str]] = []
        for state in await self.repo.due(now):
            fresh = await self.repo.get(state.chat_id, state.kind)
            if fresh is None or not fresh.expired(now):
                continue
            if state.kind == RO:
                text = await self.open_chat(state.chat_id, moderator_id=None, expired=True)
            else:
                text = await self.stop_raid(state.chat_id, moderator_id=None, expired=True)
            results.append((state.chat_id, text))
        return results
