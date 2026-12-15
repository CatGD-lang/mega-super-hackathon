"""Telegram-исполнитель действий модерации (aiogram 3.x).

Сервис модерации не знает про Telegram: он только строит план действий.
Этот модуль — единственное место, где план превращается в вызовы Bot API.
Ошибки Telegram не должны ронять обработку апдейта: сообщение уже может
быть удалено, у бота может не хватать прав, чат — быть недоступен. Поэтому
каждое действие логируется и проглатывается, а следующие действия плана
продолжают выполняться.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramRetryAfter,
)
from aiogram.types import (
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyParameters,
)

from app.db.repositories import PendingDeleteRepository
from app.services.actions import ActionKind, KeyboardRows, ModerationAction
from app.utils.settings import DEFAULT_NOTICE_TTL

Sleep = Callable[[float], Awaitable[object]]

logger = logging.getLogger(__name__)

# Telegram может попросить подождать (flood control). Ждём и повторяем один
# раз, но не дольше этого предела: иначе обработка апдейтов встанет.
MAX_RETRY_AFTER = 30.0

# Мут закрывает все способы отправки, а не только текст.
MUTE_PERMISSIONS = ChatPermissions(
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


def build_markup(rows: KeyboardRows) -> InlineKeyboardMarkup:
    """Превратить строки ``(текст, callback_data)`` в инлайн-клавиатуру."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
        ]
    )


class TelegramActionExecutor:
    """Применяет ``ModerationAction`` через Bot API."""

    def __init__(
        self,
        bot: Bot,
        *,
        notice_ttl: int = DEFAULT_NOTICE_TTL,
        clock: Callable[[], float] = time.time,
        sleep: Sleep = asyncio.sleep,
        store: PendingDeleteRepository | None = None,
    ) -> None:
        self.bot = bot
        self.store = store
        self.notice_ttl = notice_ttl
        self.clock = clock
        self.sleep = sleep
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def execute(self, action: ModerationAction) -> bool:
        """Выполнить действие и вернуть подтверждение, не пробрасывая ошибки Telegram."""
        try:
            return await self._execute(action) is not False
        except TelegramRetryAfter as exc:
            delay = float(exc.retry_after)
            if delay > MAX_RETRY_AFTER:
                logger.warning(
                    "действие %s в чате %s отложено Telegram на %.0f c — пропускаем",
                    action.kind.value,
                    action.chat_id,
                    delay,
                )
                return False
            logger.warning(
                "действие %s в чате %s: flood wait %.0f c, повтор",
                action.kind.value,
                action.chat_id,
                delay,
            )
            try:
                await self.sleep(delay)
                return await self._execute(action) is not False
            except TelegramAPIError as retry_exc:
                logger.warning(
                    "повтор действия %s в чате %s не удался: %s",
                    action.kind.value,
                    action.chat_id,
                    retry_exc,
                )
        except TelegramBadRequest as exc:
            # Частые ожидаемые случаи: сообщение уже удалено, бот не админ.
            logger.info(
                "действие %s в чате %s отклонено: %s",
                action.kind.value,
                action.chat_id,
                exc.message,
            )
        except TelegramAPIError as exc:
            logger.warning(
                "действие %s в чате %s не выполнено: %s",
                action.kind.value,
                action.chat_id,
                exc,
            )

        return False

    async def close(self) -> None:
        """Отменить отложенные удаления при остановке приложения."""
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _execute(self, action: ModerationAction) -> bool | None:
        if action.kind is ActionKind.DELETE:
            return await self._delete(action)
        elif action.kind is ActionKind.WARN:
            # Предупреждение — это текст в уведомлении, отдельного метода нет.
            logger.debug("предупреждение в чате %s учтено", action.chat_id)
        elif action.kind is ActionKind.MUTE:
            return await self._mute(action)
        elif action.kind is ActionKind.KICK:
            return await self._kick(action)
        elif action.kind is ActionKind.BAN:
            return await self._ban(action)
        elif action.kind is ActionKind.NOTIFY_ADMINS:
            await self._notify(action)
        elif action.kind is ActionKind.SEND_HELP:
            await self._send_help(action)

    async def _delete(self, action: ModerationAction) -> bool:
        if action.message_id is None:
            return False
        return await self.bot.delete_message(action.chat_id, action.message_id) is True

    async def _mute(self, action: ModerationAction) -> bool:
        if action.user_id is None:
            logger.warning("мут без user_id в чате %s", action.chat_id)
            return False
        return await self.bot.restrict_chat_member(
            action.chat_id,
            action.user_id,
            permissions=MUTE_PERMISSIONS,
            until_date=self._until(action.duration),
        )

    async def _kick(self, action: ModerationAction) -> bool:
        if action.user_id is None:
            logger.warning("кик без user_id в чате %s", action.chat_id)
            return False
        if await self.bot.ban_chat_member(action.chat_id, action.user_id) is False:
            return False
        # Снимаем бан сразу, чтобы человек мог вернуться по новой ссылке.
        return await self.bot.unban_chat_member(action.chat_id, action.user_id)

    async def _ban(self, action: ModerationAction) -> bool:
        if action.user_id is None:
            logger.warning("бан без user_id в чате %s", action.chat_id)
            return False
        return await self.bot.ban_chat_member(
            action.chat_id,
            action.user_id,
            until_date=self._until(action.duration),
        )

    async def _notify(self, action: ModerationAction) -> None:
        if not action.text:
            return
        target = action.log_channel_id or action.chat_id
        kwargs: dict[str, object] = {"disable_notification": True}
        if action.keyboard:
            kwargs["reply_markup"] = build_markup(action.keyboard)
        sent = await self.bot.send_message(target, action.text, **kwargs)
        # В чате уведомление временное; в лог-канале — постоянное.
        if self.notice_ttl > 0 and target == action.chat_id:
            await self._schedule_delete(target, getattr(sent, "message_id", None))

    async def _send_help(self, action: ModerationAction) -> None:
        if not action.text:
            return
        kwargs: dict[str, object] = {}
        if action.message_id is not None:
            # ReplyParameters — актуальная замена reply_to_message_id/
            # allow_sending_without_reply (в Bot API они помечены deprecated
            # с версии 7.0). allow_sending_without_reply=True сохраняет
            # прежнее поведение: исходное сообщение могло быть уже удалено.
            kwargs["reply_parameters"] = ReplyParameters(
                message_id=action.message_id,
                allow_sending_without_reply=True,
            )
        sent = await self.bot.send_message(action.chat_id, action.text, **kwargs)
        if self.notice_ttl > 0:
            await self._schedule_delete(action.chat_id, getattr(sent, "message_id", None))

    def _until(self, duration: int) -> int | None:
        """Срок ограничения: ``None`` — навсегда, иначе unix-время."""
        if duration <= 0:
            return None
        return int(self.clock()) + duration

    async def start(self) -> None:
        """Добрать удаления, пережившие перезапуск.

        Просроченные удаляются сразу, будущие планируются заново на
        оставшееся время. Без хранилища ничего не делает.
        """
        if self.store is None or self._closed:
            return
        try:
            pending = await self.store.list_all()
        except Exception:
            logger.exception("не удалось прочитать отложенные удаления")
            return
        now = self.clock()
        for item in pending:
            self._spawn(item.chat_id, item.message_id, max(0.0, item.delete_at - now))
        if pending:
            logger.info("восстановлено отложенных удалений: %d", len(pending))

    async def _schedule_delete(self, chat_id: int, message_id: int | None) -> None:
        if message_id is None or self._closed:
            return
        if self.store is not None:
            try:
                await self.store.add(
                    chat_id, message_id, int(self.clock()) + self.notice_ttl, now=int(self.clock())
                )
            except Exception:
                # Потеря устойчивости не должна ломать само уведомление.
                logger.exception("не удалось сохранить отложенное удаление %s", message_id)
        self._spawn(chat_id, message_id, self.notice_ttl)

    def _spawn(self, chat_id: int, message_id: int, delay: float) -> None:
        task = asyncio.create_task(self._delete_later(chat_id, message_id, delay))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _delete_later(self, chat_id: int, message_id: int, delay: float) -> None:
        try:
            if delay > 0:
                await self.sleep(delay)
            await self.bot.delete_message(chat_id, message_id)
        except asyncio.CancelledError:
            # Запись остаётся в хранилище: удаление доберётся после рестарта.
            raise
        except TelegramAPIError:
            # Сообщение могло быть удалено вручную — это нормально.
            logger.debug("не удалось удалить уведомление %s в чате %s", message_id, chat_id)
        except Exception:
            # Задача фоновая: без этого ошибка осталась бы непрочитанной.
            logger.exception("сбой отложенного удаления %s в чате %s", message_id, chat_id)
        await self._forget(chat_id, message_id)

    async def _forget(self, chat_id: int, message_id: int) -> None:
        if self.store is None:
            return
        try:
            await self.store.remove(chat_id, message_id)
        except Exception:
            logger.exception("не удалось очистить отложенное удаление %s", message_id)
