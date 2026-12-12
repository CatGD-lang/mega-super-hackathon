"""Жалоба участника ``/report``: ответом на сообщение, карточка уходит админам.

Бот ничего не наказывает: жалоба превращается в событие ручной проверки
(см. ``app.services.reports``) с обычными кнопками «Оставить / Удалить /
Предупредить / Мут / Кик / Бан / В белый список». Хендлер проверяет, на кого
можно жаловаться, и убирает сообщение-команду, если у бота есть права.
Хендлер вешается на реестр командой ``@handler`` (роутера у модуля нет).
"""

from __future__ import annotations

import logging
from typing import Any

import aiosqlite
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.contract.protocol import Store
from app.db.event_provenance import trusted_bot_id
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed, user_access
from app.handlers.manual import _say
from app.services import reports
from app.services.staff import StaffStore
from app.texts import ru

logger = logging.getLogger(__name__)


async def _forget_command(message: Message, bot: Bot) -> None:
    """Убрать сообщение с командой; без прав на удаление ничего страшного."""
    try:
        await bot.delete_message(message.chat.id, message.message_id)
    except TelegramAPIError:
        logger.debug("не удалось удалить команду жалобы в чате %s", message.chat.id)


async def _refusal(
    message: Message, bot: Bot, staff: StaffStore | aiosqlite.Connection | None
) -> str | None:
    """Почему на это сообщение жаловаться нельзя; None — можно."""
    reply = getattr(message, "reply_to_message", None)
    if reply is None or getattr(reply, "forum_topic_created", None) is not None:
        return ru.REPORT_NEED_REPLY

    chat_id = message.chat.id
    sender_chat = getattr(reply, "sender_chat", None)
    if sender_chat is not None:
        # Анонимный админ пишет от имени самого чата; каналы и прочее — без автора-участника.
        return ru.REPORT_STAFF if sender_chat.id == chat_id else ru.REPORT_NO_AUTHOR
    author = getattr(reply, "from_user", None)
    if author is None:
        return ru.REPORT_NO_AUTHOR
    if author.id == getattr(bot, "id", None) or getattr(author, "is_bot", False):
        return ru.REPORT_BOT
    if message.from_user is not None and author.id == message.from_user.id:
        return ru.REPORT_SELF
    if await user_access(bot, chat_id, author.id, staff) > Access.ALL:
        return ru.REPORT_STAFF
    return None


@handler("report")
async def cmd_report(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories | Store,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
    *,
    report_store: reports.ReportStore | None = None,
    staff_store: StaffStore | None = None,
) -> None:
    """Принять жалобу через ``report_store``; старые вызовы передают SQLite ``db``."""
    staff = staff_store if staff_store is not None else getattr(repos, "staff", None)
    staff_source = staff if staff is not None else db
    if not await ensure_allowed(message, bot, get_spec("report"), access, staff_source):
        return
    reporter = message.from_user
    if reporter is None:
        return
    refusal = await _refusal(message, bot, staff_source)
    if refusal is not None:
        await _say(message, moderation, refusal)
        return

    reply = message.reply_to_message
    assert reply is not None and reply.from_user is not None
    result = await reports.submit_report(
        repos,
        db,
        chat_id=message.chat.id,
        chat_title=getattr(message.chat, "title", None),
        message_id=reply.message_id,
        bot_id=trusted_bot_id(bot),
        reporter_id=reporter.id,
        target_id=reply.from_user.id,
        reason=command.args or "",
        excerpt=getattr(reply, "text", None) or getattr(reply, "caption", None) or "",
        executor=getattr(moderation, "executor", None),
        review=getattr(moderation, "review", None),
        store=report_store,
    )
    if result.status == reports.OK:
        text = ru.REPORT_ACCEPTED
    elif result.status == reports.DUPLICATE:
        text = ru.REPORT_DUPLICATE
    else:
        text = ru.REPORT_COOLDOWN.format(seconds=result.retry_after)
    await _forget_command(message, bot)
    await _say(message, moderation, text)
