"""Очередь проверки и экспорт: queue, case, export.

Хендлеры проверяют права и отвечают; выборки, рендер и CSV — в
``app.services.queue``. Хендлеры вешаются на реестр декоратором ``@handler``.

- ``/queue [страница]`` — открытые случаи ручной проверки, по 10 на страницу;
- ``/case <id>`` — карточка события; текст нарушения уходит только в личку
  вызвавшему, чтобы бот сам не повторял спам в группе;
- ``/export [период]`` — CSV журнала в личку вызвавшему, не в чат.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandObject
from aiogram.types import BufferedInputFile, Message

from app.commands import Access, get_spec, handler
from app.db.contract.protocol import Store
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed, resolve_access
from app.services.queue import (
    EXPORT_ROW_LIMIT,
    PeriodError,
    QueueService,
    build_csv,
    parse_period,
    queue_store_for,
    render_case,
    render_queue,
)
from app.texts import queue as tx

logger = logging.getLogger(__name__)

# Личка с ботом недоступна: пользователь не нажимал /start или заблокировал бота.
_NO_DM_ERRORS = (TelegramForbiddenError, TelegramBadRequest)


def _caller_id(message: Message) -> int | None:
    """Кому слать в личку; анонимный админ (от имени чата) — None."""
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None and sender_chat.id == message.chat.id:
        return None
    user = message.from_user
    return user.id if user is not None else None


def _first_arg(command: CommandObject | None) -> str:
    args = (command.args or "").strip() if command is not None else ""
    return args.split()[0] if args else ""


@handler("queue")
async def cmd_queue(
    message: Message,
    bot: Bot,
    repos: Repositories | Store,
    command: CommandObject | None = None,
    access: Access | None = None,
) -> None:
    """``queue [страница]``: открытые случаи, новые сверху."""
    if not await ensure_allowed(
        message, bot, get_spec("queue"), access, getattr(repos, "staff", None)
    ):
        return
    raw = _first_arg(command)
    if raw and not raw.isdecimal():
        await message.answer(tx.QUEUE_BAD_PAGE)
        return
    page = int(raw[:6]) if raw else 1
    result = await QueueService(store=queue_store_for(repos)).open_cases(message.chat.id, page=page)
    await message.answer(render_queue(result))


@handler("case")
async def cmd_case(
    message: Message,
    bot: Bot,
    repos: Repositories | Store,
    command: CommandObject | None = None,
    access: Access | None = None,
    db: Any = None,
) -> None:
    """``case <id>``: карточка события; текст — только в личку вызвавшему."""
    if access is None:
        access = await resolve_access(bot, message, getattr(repos, "staff", db))
    if not await ensure_allowed(message, bot, get_spec("case"), access):
        return
    raw = _first_arg(command).lstrip("#")
    if not raw.isdecimal() or len(raw) > 18:
        await message.answer(tx.CASE_USAGE)
        return
    service = QueueService(store=queue_store_for(repos))
    card = await service.case(message.chat.id, int(raw))
    if card is None:
        await message.answer(tx.CASE_NOT_FOUND.format(id=int(raw)))
        return
    now = int(time.time())
    read_only = access < Access.MODERATOR
    public = render_case(card, include_text=False, read_only=read_only, now=now)
    caller = _caller_id(message)
    if card.text and caller is not None:
        private = render_case(card, include_text=True, read_only=read_only, now=now)
        try:
            await bot.send_message(caller, private)
        except _NO_DM_ERRORS:
            public = f"{public}\n{tx.CASE_TEXT_NO_DM}"
        else:
            public = f"{public}\n{tx.CASE_TEXT_IN_DM}"
    await message.answer(public)


@handler("export")
async def cmd_export(
    message: Message,
    bot: Bot,
    repos: Repositories | Store,
    command: CommandObject | None = None,
    access: Access | None = None,
) -> None:
    """``export [период]``: CSV журнала событий в личку вызвавшему."""
    if not await ensure_allowed(
        message, bot, get_spec("export"), access, getattr(repos, "staff", None)
    ):
        return
    try:
        period = parse_period(command.args if command is not None else None)
    except PeriodError as exc:
        await message.answer(exc.text)
        return
    caller = _caller_id(message)
    if caller is None:
        await message.answer(tx.EXPORT_NO_USER)
        return
    result = await QueueService(store=queue_store_for(repos)).export(message.chat.id, period=period)
    if not result.rows:
        await message.answer(tx.EXPORT_EMPTY)
        return
    days = max(1, period // 86400)
    caption = tx.EXPORT_CAPTION.format(
        chat_id=message.chat.id,
        days=days,
        rows=len(result.rows),
        truncated=tx.EXPORT_TRUNCATED.format(limit=EXPORT_ROW_LIMIT) if result.truncated else "",
    )
    document = BufferedInputFile(
        build_csv(result.rows), filename=f"events_{abs(message.chat.id)}_{days}d.csv"
    )
    try:
        await bot.send_document(caller, document, caption=caption)
    except _NO_DM_ERRORS:
        await message.answer(tx.EXPORT_NO_DM)
        return
    await message.answer(tx.EXPORT_SENT)
