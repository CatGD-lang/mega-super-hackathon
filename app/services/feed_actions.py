"""Единственный потребитель очереди ручных действий над лентой (SQLite-демо).

Веб кладёт работу в таблицу ``feed_actions`` и ничего не знает про Telegram.
Этот модуль — обратная сторона: один процесс бота атомарно забирает строку
``queued``, заново проверяет права/скоуп/срок и выполняет действие один раз.
После записи успеха бот отдельно сообщает о действии в том же чате.

Инварианты:

* очередь живёт в **своём** соединении SQLite (``connect``), а не в соединении
  репозиториев бота: транзакция захвата не должна ждать/держать чужие записи;
* захват — ``BEGIN IMMEDIATE`` + ``status = 'queued'`` в ``UPDATE``: два
  процесса не возьмут одну строку;
* результат Telegram подтверждается только успешным возвратом вызова;
  сетевой/таймаут/неожиданный сбой — ``unknown``; повторной отправки нет
  никогда (строка терминальна после одной попытки);
* при старте второго процесса чужие ``running`` **не** помечаются
  ``unknown``. Статус ``unknown`` для зависшего ``running`` существует только
  на чтении (по возрасту захвата) и не приводит ни к записи, ни к retry.

Исполнение повторяет проверки веба: сессия не нужна, но членство и
``PERM_MODERATE`` актора в организации действия перепроверяются; чат должен
по-прежнему принадлежать организации и быть включён; строка ленты — не старше
срока хранения. Действующих админов чата не наказываем.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import aiosqlite
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import ChatPermissions

from app.db.database import DEFAULT_DB_PATH, connect
from app.services import portal
from app.services.feed_action_status import ACTIONS, RUNNING_STALE_SECONDS, public_status
from app.services.feed_policy import RETENTION_SECONDS
from app.services.feed_punishments import RELEASE_KINDS, active_punishments

logger = logging.getLogger(__name__)

#: Срок хранения строки ленты — тот же, что у чтения (``web/message_feed.py``).
FEED_TTL_SECONDS = RETENTION_SECONDS
#: Мут из ленты — на один час.
MUTE_SECONDS = 60 * 60
#: Пауза между опросами пустой очереди.
POLL_SECONDS = 2.0

#: Действия, которым нужен автор сообщения.
ISSUE_ACTIONS = frozenset({"mute", "ban", "kick"})
TARGET_ACTIONS = ISSUE_ACTIONS | RELEASE_KINDS.keys()
#: Действия, которым нужно право удалять сообщения.
DELETE_ACTIONS = frozenset({"delete"})
#: Действия, которым нужно право закреплять сообщения.
PIN_ACTIONS = frozenset({"pin", "unpin"})

_ACTION_NOTICES = {
    "mute": "🔇 Участнику (ID {user_id}) запрещено писать в чате\n⏱ Срок: 1 час",
    "ban": "🔴 Участник (ID {user_id}) заблокирован в чате\n⏱ Срок: бессрочно",
    "unmute": "🔊 Для участника (ID {user_id}) восстановлены общие права чата.",
    "unban": "🔓 Блокировка участника (ID {user_id}) снята.",
    "kick": "Участник (ID {user_id}) исключён из чата.",
    "pin": "📌 Сообщение №{message_id} закреплено.",
    "unpin": "Сообщение №{message_id} откреплено.",
    "delete": "Сообщение №{message_id} удалено.",
}

_ADMIN_STATUSES = frozenset({"administrator", "creator"})
_MUTE_PERMISSIONS = ChatPermissions(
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
)


@dataclass(frozen=True, slots=True)
class ClaimedAction:
    """Строка очереди, захваченная этим процессом."""

    id: int
    chat_id: int
    message_id: int
    org_id: int
    actor_telegram_id: int
    action: str
    target_user_id: int | None
    session_digest: str | None
    claim_token: str
    punishment_id: int | None = None


class FeedActionConsumer:
    """Забирает и исполняет действия из ``feed_actions``."""

    def __init__(
        self,
        bot: Bot,
        *,
        db_path: Path | str = DEFAULT_DB_PATH,
        allowed_chat_ids: tuple[int, ...] = (),
        clock: Callable[[], float] = time.time,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self.bot = bot
        self.db_path = Path(db_path)
        self.allowed_chat_ids = frozenset(int(chat_id) for chat_id in allowed_chat_ids)
        self.clock = clock
        self.poll_seconds = poll_seconds
        self._conn: aiosqlite.Connection | None = None

    async def _connection(self) -> aiosqlite.Connection:
        """Отдельное соединение очереди; открывается лениво и живёт до ``close``."""
        if self._conn is None:
            self._conn = await connect(self.db_path)
        return self._conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # --- Захват ------------------------------------------------------------

    async def claim(self, *, now: int | None = None) -> ClaimedAction | None:
        """Атомарно забрать самую старую строку ``queued``."""
        conn = await self._connection()
        timestamp = int(self.clock()) if now is None else int(now)
        token = secrets.token_hex(16)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            async with conn.execute(
                """SELECT id, chat_id, message_id, org_id, actor_telegram_id,
                          action, target_user_id, session_digest, punishment_id
                   FROM feed_actions
                   WHERE platform = 'telegram' AND actor_platform = 'telegram'
                     AND status = 'queued'
                   ORDER BY created_at, id
                   LIMIT 1"""
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                await conn.commit()
                return None
            cursor = await conn.execute(
                """UPDATE feed_actions
                   SET status = 'running', claim_token = ?, claimed_at = ?,
                       started_at = COALESCE(started_at, ?), attempts = attempts + 1,
                       updated_at = ?
                    WHERE platform = 'telegram' AND actor_platform = 'telegram'
                      AND id = ? AND status = 'queued'""",
                (token, timestamp, timestamp, timestamp, row["id"]),
            )
            if cursor.rowcount != 1:
                await conn.rollback()
                return None
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        return ClaimedAction(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            message_id=int(row["message_id"]),
            org_id=int(row["org_id"]),
            actor_telegram_id=int(row["actor_telegram_id"]),
            action=str(row["action"]),
            target_user_id=None if row["target_user_id"] is None else int(row["target_user_id"]),
            session_digest=(
                None if row["session_digest"] is None else str(row["session_digest"])
            ),
            claim_token=token,
            punishment_id=row["punishment_id"],
        )

    async def _finish(
        self,
        claimed: ClaimedAction,
        status: str,
        code: str | None,
        *,
        user_id: int | None = None,
        until: int | None = None,
    ) -> None:
        """Записать терминальный статус ровно для своего захвата."""
        conn = await self._connection()
        timestamp = int(self.clock())
        try:
            async with conn.execute(
                """UPDATE feed_actions
                   SET status = ?, error_code = ?, finished_at = ?, updated_at = ?,
                       claim_token = NULL
                    WHERE platform = 'telegram' AND actor_platform = 'telegram'
                      AND id = ? AND claim_token = ? AND status = 'running'""",
                (status, code, timestamp, timestamp, claimed.id, claimed.claim_token),
            ) as cur:
                changed = cur.rowcount == 1
            if changed and status == "succeeded" and user_id is not None:
                await self._record_success(conn, claimed, user_id, timestamp, until)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    async def _record_success(
        self, conn: aiosqlite.Connection, claimed: ClaimedAction, user_id: int,
        timestamp: int, until: int | None,
    ) -> None:
        if claimed.action in ISSUE_ACTIONS:
            created_at = until - MUTE_SECONDS if until is not None else timestamp
            await conn.execute(
                 """INSERT INTO punishments(platform, chat_id, user_id, kind, until, source,
                                           moderator_id, reason, created_at)
                    VALUES ('telegram', ?, ?, ?, ?, 'manual', ?, 'web feed', ?)""",
                (claimed.chat_id, user_id, claimed.action, until,
                 claimed.actor_telegram_id, created_at),
            )
        elif claimed.action in RELEASE_KINDS:
            # Telegram lifts the restriction for the user, not just one historical record.
            # Do not mark a newly issued punishment as revoked.
            await conn.execute(
                """UPDATE punishments SET revoked_at = ?
                    WHERE platform = 'telegram' AND chat_id = ?
                      AND user_id = ? AND kind = ? AND id <= ?
                     AND revoked_at IS NULL AND (until IS NULL OR until > ?)""",
                (timestamp, claimed.chat_id, user_id, RELEASE_KINDS[claimed.action],
                 claimed.punishment_id, timestamp),
            )

    # --- Проверки ----------------------------------------------------------

    async def _feed_user(
        self, claimed: ClaimedAction, *, now: int
    ) -> tuple[int | None, str | None]:
        """Перепроверить чат/организацию/строку; вернуть ``(user_id, error)``."""
        conn = await self._connection()
        async with conn.execute(
            """SELECT c.org_id, c.enabled FROM chats c
                JOIN message_feed_groups g ON g.platform = c.platform AND g.chat_id = c.chat_id
                WHERE c.platform = 'telegram' AND c.chat_id = ?""",
            (claimed.chat_id,),
        ) as cur:
            chat = await cur.fetchone()
        if (
            chat is None
            or chat["org_id"] is None
            or int(chat["org_id"]) != claimed.org_id
            or not int(chat["enabled"])
        ):
            return None, "chat_unavailable"
        async with conn.execute(
            """SELECT user_id, created_at FROM message_feed_entries
                WHERE platform = 'telegram' AND chat_id = ? AND message_id = ? AND org_id = ?
               ORDER BY created_at DESC, edit_id DESC LIMIT 1""",
            (claimed.chat_id, claimed.message_id, claimed.org_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None, "message_missing"
        if int(row["created_at"]) <= now - FEED_TTL_SECONDS:
            return None, "feed_expired"
        user_id = row["user_id"]
        return (int(user_id) if user_id is not None else None), None

    async def _session_allowed(self, claimed: ClaimedAction) -> bool:
        """Сессия из момента постановки ещё жива и привязана к этой организации."""
        if claimed.session_digest is None:
            return False
        conn = await self._connection()
        timestamp = int(self.clock())
        async with conn.execute(
            "SELECT active_org_id, expires_at FROM portal_sessions "
            "WHERE platform = 'telegram' AND token = ? AND telegram_id = ?",
            (claimed.session_digest, claimed.actor_telegram_id),
        ) as cur:
            session = await cur.fetchone()
        if (
            session is None
            or int(session["expires_at"]) <= timestamp
            or session["active_org_id"] is None
            or int(session["active_org_id"]) != claimed.org_id
        ):
            return False
        perms = await portal.member_permissions(
            conn, claimed.org_id, claimed.actor_telegram_id
        )
        return portal.PERM_MODERATE in perms

    async def _member(self, chat_id: int, user_id: int) -> tuple[object | None, str | None]:
        """``get_chat_member`` с безопасной классификацией сбоя."""
        try:
            return await self.bot.get_chat_member(chat_id, user_id), None
        except TelegramRetryAfter:
            return None, "unknown:flood_wait"
        except (TelegramNetworkError, TelegramServerError):
            return None, "unknown:network"
        except TelegramForbiddenError:
            return None, "failed:forbidden"
        except TelegramBadRequest:
            return None, "failed:target_missing"
        except TelegramAPIError:
            return None, "unknown:internal"

    # --- Исполнение --------------------------------------------------------

    def _bot_id(self) -> int | None:
        try:
            return int(self.bot.id)
        except Exception:  # noqa: BLE001 - без реального id права не проверить
            return None

    async def _bot_rights(self, claimed: ClaimedAction) -> str | None:
        """Проверить, что бот — админ с нужным правом; вернуть ошибку или ``None``."""
        bot_id = self._bot_id()
        if bot_id is None:
            return "unknown:bot_unresolved"
        member, error = await self._member(claimed.chat_id, bot_id)
        if error is not None:
            return "failed:no_rights" if error == "failed:forbidden" else error
        assert member is not None
        raw_status = getattr(member, "status", "unknown")
        status = str(getattr(raw_status, "value", raw_status))
        if status not in _ADMIN_STATUSES:
            return "failed:no_rights"
        owner = status == "creator"
        if claimed.action in DELETE_ACTIONS:
            ok = owner or bool(getattr(member, "can_delete_messages", False))
        elif claimed.action in PIN_ACTIONS:
            ok = owner or bool(getattr(member, "can_pin_messages", False))
        else:
            ok = owner or bool(getattr(member, "can_restrict_members", False))
        return None if ok else "failed:no_rights"

    async def _target_check(self, claimed: ClaimedAction, user_id: int) -> str | None:
        """Не наказываем админов чата и проверяем, что цель ещё в чате."""
        member, error = await self._member(claimed.chat_id, user_id)
        if error is not None:
            return error
        assert member is not None
        raw_status = getattr(member, "status", "unknown")
        status = str(getattr(raw_status, "value", raw_status))
        if status in _ADMIN_STATUSES:
            return "failed:target_is_admin"
        if claimed.action == "unban":
            return None if status == "kicked" else "failed:punishment_changed"
        if claimed.action == "unmute":
            muted = status == "restricted" and getattr(member, "can_send_messages", None) is False
            return None if muted else "failed:punishment_changed"
        if status in {"left", "kicked"}:
            return "failed:target_missing"
        return None

    async def _call(
        self, claimed: ClaimedAction, user_id: int | None, *, until: int | None
    ) -> str | None:
        """Один вызов Bot API; вернуть ``(status, code)``-строку ошибки или ``None``."""
        try:
            if claimed.action == "delete":
                result = await self.bot.delete_message(claimed.chat_id, claimed.message_id)
            elif claimed.action == "pin":
                result = await self.bot.pin_chat_message(
                    claimed.chat_id, claimed.message_id, disable_notification=False
                )
            elif claimed.action == "unpin":
                result = await self.bot.unpin_chat_message(
                    chat_id=claimed.chat_id, message_id=claimed.message_id
                )
            elif claimed.action == "mute":
                assert user_id is not None
                result = await self.bot.restrict_chat_member(
                    claimed.chat_id,
                    user_id,
                    permissions=_MUTE_PERMISSIONS,
                    until_date=until,
                )
            elif claimed.action == "ban":
                assert user_id is not None
                result = await self.bot.ban_chat_member(claimed.chat_id, user_id)
            elif claimed.action == "unmute":
                assert user_id is not None
                chat = await self.bot.get_chat(claimed.chat_id)
                if chat.permissions is None:
                    return "failed:rejected"
                result = await self.bot.restrict_chat_member(
                    claimed.chat_id, user_id, permissions=chat.permissions,
                    use_independent_chat_permissions=True,
                )
            elif claimed.action == "unban":
                assert user_id is not None
                result = await self.bot.unban_chat_member(
                    claimed.chat_id, user_id, only_if_banned=True
                )
            elif claimed.action == "kick":
                assert user_id is not None
                # Официальный кик: снять текущего участника и разрешить вернуться.
                # only_if_banned=False удаляет и не оставляет бан.
                result = await self.bot.unban_chat_member(
                    claimed.chat_id, user_id, only_if_banned=False
                )
            else:  # pragma: no cover - набор действий закрыт CHECK-ом
                return "failed:rejected"
        except TelegramRetryAfter:
            # Telegram не просил повторять «возможно исполненное» — не шлём снова.
            return "unknown:flood_wait"
        except TelegramForbiddenError:
            return "failed:forbidden"
        except TelegramBadRequest:
            return "failed:rejected"
        except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError):
            return "unknown:network"
        except TelegramAPIError:
            return "unknown:internal"
        except Exception:  # noqa: BLE001 - неподтверждённый сбой не повторяем
            logger.exception("неожиданный сбой действия %s в очереди", claimed.id)
            return "unknown:internal"
        return None if result is not None and result is not False else "unknown:unconfirmed"

    async def _prepare(self, claimed: ClaimedAction) -> tuple[int | None, str | None]:
        """Полный префлайт; вернуть ``(user_id, 'status:code')`` при отказе."""
        if self.allowed_chat_ids and claimed.chat_id not in self.allowed_chat_ids:
            return None, "failed:chat_not_allowed"
        now = int(self.clock())
        user_id, error = await self._feed_user(claimed, now=now)
        if error is not None:
            return None, f"failed:{error}"
        if not await self._session_allowed(claimed):
            return None, "failed:session_invalid"
        if claimed.action in TARGET_ACTIONS:
            if user_id is None:
                return None, "failed:no_target"
            error = await self._target_check(claimed, user_id)
            if error is not None:
                return None, error
        error = await self._bot_rights(claimed)
        if error is not None:
            return None, error
        if claimed.action in RELEASE_KINDS:
            if user_id is None or user_id != claimed.target_user_id:
                return None, "failed:punishment_changed"
            active = await active_punishments(
                await self._connection(), claimed.chat_id, {user_id}, now=int(self.clock()),
            )
            current = active.get(user_id, {}).get(RELEASE_KINDS[claimed.action])
            if current is None or current["id"] != str(claimed.punishment_id):
                return None, "failed:punishment_changed"
        return user_id, None

    async def _announce(self, claimed: ClaimedAction, user_id: int | None) -> None:
        text = _ACTION_NOTICES[claimed.action].format(
            user_id=user_id, message_id=claimed.message_id
        )
        try:
            await self.bot.send_message(
                chat_id=claimed.chat_id, text=f"Модерация: {text}", request_timeout=5
            )
        except Exception as exc:
            # Не меняем уже записанный успех и не повторяем ни действие, ни уведомление.
            logger.warning(
                "доставка уведомления о действии %s не подтверждена: %s",
                claimed.id, type(exc).__name__,
            )

    async def process(self, claimed: ClaimedAction) -> None:
        """Выполнить захваченное действие и записать терминальный статус."""
        if claimed.action not in ACTIONS:
            await self._finish(claimed, "failed", "rejected")
            return
        user_id, error = await self._prepare(claimed)
        if error is not None:
            status, _, code = error.partition(":")
            await self._finish(claimed, status, code or None)
            return
        until = int(self.clock()) + MUTE_SECONDS if claimed.action == "mute" else None
        error = await self._call(claimed, user_id, until=until)
        if error is None:
            await self._finish(claimed, "succeeded", None, user_id=user_id, until=until)
            await self._announce(claimed, user_id)
            return
        status, _, code = error.partition(":")
        await self._finish(claimed, status, code or None)

    async def run_once(self) -> bool:
        """Забрать и обработать не больше одной строки; ``True`` — что-то было."""
        claimed = await self.claim()
        if claimed is None:
            return False
        try:
            await self.process(claimed)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Сам процесс уже пишет unknown на неожиданных сбоях; здесь — только
            # чтобы цикл не умер, строку оставляем как есть.
            logger.exception("сбой обработки действия %s", claimed.id)
        return True

    async def run_forever(self) -> None:
        while True:
            try:
                processed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("сбой цикла ручных действий ленты")
                processed = False
            if not processed:
                await asyncio.sleep(self.poll_seconds)


__all__ = [
    "ACTIONS",
    "ClaimedAction",
    "FeedActionConsumer",
    "MUTE_SECONDS",
    "POLL_SECONDS",
    "RUNNING_STALE_SECONDS",
    "public_status",
]
