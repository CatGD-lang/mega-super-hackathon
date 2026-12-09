"""Закрепы (/pin, /npin, /unpin, /unpinall) и настройки варнов (/warnlimit, /warnaction).

Хендлеры регистрируются в реестре ``app.commands`` декоратором ``@handler`` и
подключаются к роутеру через ``bind_commands``; модуль должен быть импортирован
до сборки роутера (это делает ``app.handlers.commands``).

Закрепы доступны модераторам и админам. Перед вызовом Bot API проверяется
право бота ``can_pin_messages``, чтобы вместо сухой ошибки Telegram человек
получил понятную подсказку. Настройки варнов — только админам.
"""

from __future__ import annotations

import html

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed
from app.services.strikes import Punishment
from app.services.warn_settings import (
    WarnActionError,
    describe_chat_limit,
    parse_warn_action,
    parse_warn_limit,
)
from app.texts import ru

_ADMIN_STATUSES = frozenset({"administrator", "creator"})


def _reply_of(message: Message) -> Message | None:
    """Сообщение из ответа; служебное «тема создана» реплаем не считается."""
    reply = message.reply_to_message
    if reply is None or getattr(reply, "forum_topic_created", None) is not None:
        return None
    return reply


async def _allowed(message: Message, bot: Bot, name: str, access: Access | None) -> bool:
    return await ensure_allowed(message, bot, get_spec(name), access)


def _error_text(exc: TelegramAPIError) -> str:
    return html.escape(getattr(exc, "message", None) or str(exc))


async def _bot_can_pin(message: Message, bot: Bot) -> bool:
    """Проверить право бота закреплять; при отказе сам отвечает в чат."""
    try:
        member = await bot.get_chat_member(message.chat.id, bot.id)
    except TelegramAPIError as exc:
        await message.answer(ru.PIN_FAILED.format(error=_error_text(exc)))
        return False

    raw_status = getattr(member, "status", "unknown")
    status = str(getattr(raw_status, "value", raw_status))
    if status not in _ADMIN_STATUSES:
        await message.answer(ru.PIN_BOT_NOT_ADMIN)
        return False
    if status != "creator" and not getattr(member, "can_pin_messages", False):
        await message.answer(ru.PIN_BOT_NO_RIGHT)
        return False
    return True


async def _pin(
    message: Message,
    bot: Bot,
    access: Access | None,
    *,
    name: str,
    notify: bool,
) -> None:
    """Общая часть /pin и /npin: закрепить сообщение из ответа."""
    if not await _allowed(message, bot, name, access):
        return
    reply = _reply_of(message)
    if reply is None:
        await message.answer(ru.PIN_NEED_REPLY)
        return
    if not await _bot_can_pin(message, bot):
        return
    try:
        await bot.pin_chat_message(
            message.chat.id,
            reply.message_id,
            disable_notification=not notify,
        )
    except TelegramAPIError as exc:
        await message.answer(ru.PIN_FAILED.format(error=_error_text(exc)))
        return
    await message.answer(ru.NPIN_DONE if notify else ru.PIN_DONE)


@handler("pin")
async def cmd_pin(message: Message, bot: Bot, access: Access | None = None) -> None:
    """Закрепить сообщение из ответа без уведомления участников."""
    await _pin(message, bot, access, name="pin", notify=False)


@handler("npin")
async def cmd_npin(message: Message, bot: Bot, access: Access | None = None) -> None:
    """Закрепить сообщение из ответа и уведомить участников."""
    await _pin(message, bot, access, name="npin", notify=True)


@handler("unpin")
async def cmd_unpin(message: Message, bot: Bot, access: Access | None = None) -> None:
    """Открепить сообщение из ответа, а без ответа — последнее закреплённое."""
    if not await _allowed(message, bot, "unpin", access):
        return
    if not await _bot_can_pin(message, bot):
        return
    reply = _reply_of(message)
    try:
        if reply is not None:
            await bot.unpin_chat_message(message.chat.id, message_id=reply.message_id)
        else:
            await bot.unpin_chat_message(message.chat.id)
    except TelegramAPIError as exc:
        await message.answer(ru.PIN_FAILED.format(error=_error_text(exc)))
        return
    await message.answer(ru.UNPIN_DONE if reply is not None else ru.UNPIN_LAST_DONE)


@handler("unpinall")
async def cmd_unpinall(message: Message, bot: Bot, access: Access | None = None) -> None:
    """Открепить все сообщения чата."""
    if not await _allowed(message, bot, "unpinall", access):
        return
    if not await _bot_can_pin(message, bot):
        return
    try:
        await bot.unpin_all_chat_messages(message.chat.id)
    except TelegramAPIError as exc:
        await message.answer(ru.PIN_FAILED.format(error=_error_text(exc)))
        return
    await message.answer(ru.UNPINALL_DONE)


@handler("warnlimit")
async def cmd_warnlimit(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или изменить лимит предупреждений (1..20)."""
    if not await _allowed(message, bot, "warnlimit", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    raw = (command.args or "").strip()
    if not raw:
        await message.answer(
            ru.WARNLIMIT_CURRENT.format(limit=chat.max_warnings, action=describe_chat_limit(chat))
        )
        return

    limit = parse_warn_limit(raw)
    if limit is None:
        await message.answer(ru.WARNLIMIT_INVALID)
        return

    updated = await repos.chats.update(chat.chat_id, max_warnings=limit) or chat
    await message.answer(
        ru.WARNLIMIT_SET.format(limit=updated.max_warnings, action=describe_chat_limit(updated))
    )


@handler("warnaction")
async def cmd_warnaction(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или изменить действие при достижении лимита предупреждений."""
    if not await _allowed(message, bot, "warnaction", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    raw = (command.args or "").strip()
    if not raw:
        await message.answer(ru.WARNACTION_CURRENT.format(action=describe_chat_limit(chat)))
        return

    try:
        parsed = parse_warn_action(raw)
    except WarnActionError as exc:
        await message.answer(exc.text)
        return

    action = parsed.action.value if isinstance(parsed.action, Punishment) else None
    updated = (
        await repos.chats.update(
            chat.chat_id,
            limit_action=action,
            limit_duration=parsed.duration,
        )
        or chat
    )
    await message.answer(ru.WARNACTION_SET.format(action=describe_chat_limit(updated)))
