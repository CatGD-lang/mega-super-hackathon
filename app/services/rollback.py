"""Откат наказаний бота: ``unmuteall <срок>`` и ``unbanall <срок>``.

Источник правды — таблица ``punishments`` (миграция 003). Откатываются только
муты и баны, которые выдал сам бот (``source`` auto и manual) не раньше чем
``now - окно``, и только действующие: не снятые и с неистёкшим сроком.
Наказания, выданные не ботом (через интерфейс Telegram), записей не имеют
и не трогаются.

Снятие — как у ручных ``unmute``/``unban`` (``app.services.manual``): мут —
права чата по умолчанию (``get_chat().permissions``), бан —
``unban_chat_member(only_if_banned=True)``. Права бота проверяются один раз,
затем каждый участник снимается отдельным вызовом, и отказ Telegram на одном
не останавливает остальных. После успеха все действующие записи этого вида у
участника получают ``revoked_at`` (Telegram снял ограничение целиком); при
отказе записи остаются, и повтор команды попробует снова только их. Итог
пишется одним событием в ``events`` (``action='manual:unmuteall'`` и т. п.),
чтобы массовый откат был виден в ``/lastlog``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter

from app.db.repositories import Repositories
from app.services.manual import (
    DEFAULT_PERMISSIONS,
    ManualError,
    ManualService,
    parse_args,
    telegram_error_text,
)
from app.services.strikes import format_duration
from app.texts import rollback as texts

logger = logging.getLogger(__name__)

Sleep = Callable[[float], Awaitable[object]]
Lift = Callable[[int], Awaitable[Any]]

# Дольше этого flood control не ждём: остальных снимет повтор команды.
MAX_FLOOD_WAIT = 30
# Сколько id участников сохранять в событии журнала.
LOG_IDS_LIMIT = 50


def parse_window(args: str | None) -> int | None:
    """Окно отката в секундах из аргументов команды.

    Срок разбирается так же, как у ``mute`` (``parse_args``): ``30m``, ``2h``,
    ``1d``, ``1w``, ``2d 3h``, по-русски ``м ч д н``. None — срока нет или
    после него есть лишние слова: массовую команду без ясного срока не
    выполняем. Неверный срок — ``ManualError`` с готовым текстом.
    """
    parsed = parse_args((args or "").strip(), allow_duration=True, allow_target=False)
    if parsed.duration is None or parsed.reason:
        return None
    return parsed.duration


@dataclass(frozen=True, slots=True)
class RollbackResult:
    """Итог отката: ``text`` — ответ в чат, ``lifted``/``failed`` — id участников."""

    ok: bool
    text: str
    lifted: tuple[int, ...] = ()
    failed: tuple[int, ...] = ()
    event_id: int | None = None


@dataclass(frozen=True, slots=True)
class _Mode:
    command: str
    kind: str
    none_text: str
    done_text: str


MUTE_MODE = _Mode("unmuteall", "mute", texts.ROLLBACK_MUTE_NONE, texts.ROLLBACK_MUTE_DONE)
BAN_MODE = _Mode("unbanall", "ban", texts.ROLLBACK_BAN_NONE, texts.ROLLBACK_BAN_DONE)


class RollbackService:
    """Массовое снятие мутов и банов бота. Состояния не хранит."""

    def __init__(
        self,
        bot: Bot,
        repos: Repositories,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.bot = bot
        self.repos = repos
        self.clock = clock
        self.sleep = sleep

    async def unmute_all(
        self, chat_id: int, window: int, *, moderator_id: int | None
    ) -> RollbackResult:
        """Вернуть права чата по умолчанию всем, кого бот замутил за ``window`` секунд."""
        return await self._rollback(MUTE_MODE, chat_id, window, moderator_id)

    async def unban_all(
        self, chat_id: int, window: int, *, moderator_id: int | None
    ) -> RollbackResult:
        """Разбанить всех, кого бот забанил за ``window`` секунд."""
        return await self._rollback(BAN_MODE, chat_id, window, moderator_id)

    async def rollback_all(
        self, chat_id: int, window: int, *, moderator_id: int | None
    ) -> RollbackResult:
        """Снять и муты, и баны бота за окно — одна команда ``/rollback``.

        Каждый вид откатывается своим проходом: у мута и бана разные вызовы
        Telegram и разные записи журнала. Пустые проходы в ответ не попадают.
        """
        period = format_duration(window)
        mute = await self.unmute_all(chat_id, window, moderator_id=moderator_id)
        ban = await self.unban_all(chat_id, window, moderator_id=moderator_id)
        # Ошибку прав (или иную причину ``ok=False``) нельзя проглотить:
        # иначе на «снимать нечего» жалоба на права потеряется.
        parts = [
            result.text for result in (mute, ban) if result.lifted or result.failed or not result.ok
        ]
        if not parts:
            return RollbackResult(True, texts.ROLLBACK_NONE.format(period=period))
        return RollbackResult(
            mute.ok and ban.ok and not (mute.failed or ban.failed),
            "\n".join(parts),
            mute.lifted + ban.lifted,
            mute.failed + ban.failed,
            ban.event_id or mute.event_id,
        )

    async def candidates(self, chat_id: int, kind: str, window: int, *, now: int) -> list[int]:
        """Участники с действующими наказаниями ``kind`` от бота за окно, по порядку выдачи."""
        async with self.repos.punishments.conn.execute(
            """
            SELECT user_id FROM punishments
            WHERE platform = 'telegram' AND chat_id = ? AND kind = ? AND revoked_at IS NULL
              AND created_at >= ? AND (until IS NULL OR until > ?)
            GROUP BY user_id
            ORDER BY MIN(id)
            """,
            (chat_id, kind, now - int(window), now),
        ) as cur:
            rows = await cur.fetchall()
        return [int(row[0]) for row in rows]

    # --- ход отката ---------------------------------------------------------

    async def _rollback(
        self, mode: _Mode, chat_id: int, window: int, moderator_id: int | None
    ) -> RollbackResult:
        now = self._now()
        period = format_duration(window)
        users = await self.candidates(chat_id, mode.kind, window, now=now)
        if not users:
            return RollbackResult(True, mode.none_text.format(period=period))
        try:
            # Та же проверка прав бота, что у ручных команд, но один раз на весь откат.
            await ManualService(self.bot, self.repos, clock=self.clock)._check_bot_rights(
                chat_id, "restrict"
            )
            lift = await self._lifter(mode, chat_id)
        except ManualError as exc:
            return RollbackResult(False, exc.text)

        lifted: list[int] = []
        failed: list[int] = []
        error: str | None = None
        for index, user_id in enumerate(users):
            try:
                await self._lift_one(lift, user_id)
            except TelegramRetryAfter as exc:
                # Ждать дольше разумного не будем: остальных снимет повтор команды.
                failed.extend(users[index:])
                error = error or texts.ROLLBACK_FLOOD.format(seconds=exc.retry_after)
                break
            except TelegramAPIError as exc:
                logger.info("%s: не снято с %s в чате %s: %s", mode.command, user_id, chat_id, exc)
                failed.append(user_id)
                error = error or telegram_error_text(exc)
                continue
            await self.repos.punishments.revoke_active(chat_id, user_id, (mode.kind,), now=now)
            lifted.append(user_id)

        event_id = await self._log(mode, chat_id, window, moderator_id, lifted, failed, now)
        text = mode.done_text.format(period=period, count=len(lifted))
        if failed:
            text += texts.ROLLBACK_FAILED.format(count=len(failed), error=error)
        return RollbackResult(not failed, text, tuple(lifted), tuple(failed), event_id)

    async def _lifter(self, mode: _Mode, chat_id: int) -> Lift:
        """Функция снятия одного участника; для мута права чата читаются один раз."""
        if mode is BAN_MODE:

            async def unban(user_id: int) -> Any:
                return await self.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)

            return unban

        try:
            chat = await self.bot.get_chat(chat_id)
        except TelegramAPIError as exc:
            raise ManualError(telegram_error_text(exc)) from exc
        permissions = getattr(chat, "permissions", None) or DEFAULT_PERMISSIONS

        async def unmute(user_id: int) -> Any:
            return await self.bot.restrict_chat_member(chat_id, user_id, permissions=permissions)

        return unmute

    async def _lift_one(self, lift: Lift, user_id: int) -> None:
        """Снять одного; на короткий flood control — подождать и повторить один раз."""
        try:
            await lift(user_id)
        except TelegramRetryAfter as exc:
            if exc.retry_after > MAX_FLOOD_WAIT:
                raise
            await self.sleep(exc.retry_after)
            await lift(user_id)

    async def _log(
        self,
        mode: _Mode,
        chat_id: int,
        window: int,
        moderator_id: int | None,
        lifted: list[int],
        failed: list[int],
        now: int,
    ) -> int:
        """Одно событие на весь откат: кто запустил, окно, сколько снято и не снято."""
        return await self.repos.events.add(
            chat_id,
            verdict="allow",
            score=0,
            findings=[
                {
                    "rule_id": f"manual_{mode.command}",
                    "title": f"ручное: {mode.command}",
                    "category": "MANUAL",
                    "severity": "INFO",
                    "score": 0,
                    "moderator_id": moderator_id,
                    "window": int(window),
                    "lifted": len(lifted),
                    "failed": len(failed),
                    "lifted_ids": lifted[:LOG_IDS_LIMIT],
                    "failed_ids": failed[:LOG_IDS_LIMIT],
                }
            ],
            action=f"manual:{mode.command}",
            now=now,
        )

    def _now(self) -> int:
        return int(self.clock())
