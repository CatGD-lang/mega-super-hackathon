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
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup

from app.services.actions import ActionKind, KeyboardRows, ModerationAction
from app.utils.settings import DEFAULT_NOTICE_TTL

Sleep = Callable[[float], Awaitable[object]]

logger = logging.getLogger(__name__)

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
    ) -> None:
        self.bot = bot
        self.notice_ttl = notice_ttl
        self.clock = clock
        self.sleep = sleep
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def execute(self, action: ModerationAction) -> None:
        """Выполнить действие, не пробрасывая ошибки Telegram наверх."""
        try:
            await self._execute(action)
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

    async def close(self) -> None:
        """Отменить отложенные удаления при остановке приложения."""
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _execute(self, action: ModerationAction) -> None:
        if action.kind is ActionKind.DELETE:
            await self._delete(action)
        elif action.kind is ActionKind.WARN:
            # Предупреждение — это текст в уведомлении, отдельного метода нет.
            logger.debug("предупреждение в чате %s учтено", action.chat_id)
        elif action.kind is ActionKind.MUTE:
            await self._mute(action)
        elif action.kind is ActionKind.KICK:
            await self._kick(action)
        elif action.kind is ActionKind.BAN:
            await self._ban(action)
        elif action.kind is ActionKind.NOTIFY_ADMINS:
            await self._notify(action)
        elif action.kind is ActionKind.SEND_HELP:
            await self._send_help(action)

    async def _delete(self, action: ModerationAction) -> None:
        if action.message_id is None:
            return
        await self.bot.delete_message(action.chat_id, action.message_id)

    async def _mute(self, action: ModerationAction) -> None:
        if action.user_id is None:
            logger.warning("мут без user_id в чате %s", action.chat_id)
            return
        await self.bot.restrict_chat_member(
            action.chat_id,
            action.user_id,
            permissions=MUTE_PERMISSIONS,
            until_date=self._until(action.duration),
        )

    async def _kick(self, action: ModerationAction) -> None:
        if action.user_id is None:
            logger.warning("кик без user_id в чате %s", action.chat_id)
            return
        await self.bot.ban_chat_member(action.chat_id, action.user_id)
        # Снимаем бан сразу, чтобы человек мог вернуться по новой ссылке.
        await self.bot.unban_chat_member(action.chat_id, action.user_id)

    async def _ban(self, action: ModerationAction) -> None:
        if action.user_id is None:
            logger.warning("бан без user_id в чате %s", action.chat_id)
            return
        await self.bot.ban_chat_member(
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
            self._schedule_delete(target, getattr(sent, "message_id", None))

    async def _send_help(self, action: ModerationAction) -> None:
        if not action.text:
            return
        kwargs: dict[str, object] = {}
        if action.message_id is not None:
            kwargs["reply_to_message_id"] = action.message_id
            kwargs["allow_sending_without_reply"] = True
        sent = await self.bot.send_message(action.chat_id, action.text, **kwargs)
        if self.notice_ttl > 0:
            self._schedule_delete(action.chat_id, getattr(sent, "message_id", None))

    def _until(self, duration: int) -> int | None:
        """Срок ограничения: ``None`` — навсегда, иначе unix-время."""
        if duration <= 0:
            return None
        return int(self.clock()) + duration

    def _schedule_delete(self, chat_id: int, message_id: int | None) -> None:
        if message_id is None or self._closed:
            return
        task = asyncio.create_task(self._delete_later(chat_id, message_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _delete_later(self, chat_id: int, message_id: int) -> None:
        try:
            await self.sleep(self.notice_ttl)
            await self.bot.delete_message(chat_id, message_id)
        except asyncio.CancelledError:
            raise
        except TelegramAPIError:
            # Сообщение могло быть удалено вручную — это нормально.
            logger.debug("не удалось удалить уведомление %s в чате %s", message_id, chat_id)
        except Exception:
            # Задача фоновая: без этого ошибка осталась бы непрочитанной.
            logger.exception("сбой отложенного удаления %s в чате %s", message_id, chat_id)
