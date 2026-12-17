"""Инлайн-кнопки ручной проверки: решения админов по ``event_id``.

Уведомление о спорном сообщении приходит с клавиатурой
``review:<action>:<event_id>``. Хендлер только проверяет права и
показывает результат; сами действия планирует и применяет
``ModerationService.resolve_review``.
"""

from __future__ import annotations

import logging
from html import escape

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery

from app.commands import Access
from app.db.contract.protocol import Store
from app.db.repositories import Repositories
from app.filters.roles import user_access
from app.keyboards import admin as review_keys
from app.keyboards.admin import parse_review_callback
from app.middlewares.throttle import CallbackThrottleMiddleware
from app.services.moderation import ModerationService
from app.services.queue import queue_store_for
from app.services.staff import staff_for
from app.texts import ru

logger = logging.getLogger(__name__)

DECISION_TEXTS = {
    review_keys.KEEP: ru.REVIEW_KEEP_DONE,
    review_keys.DELETE: ru.REVIEW_DELETE_DONE,
    review_keys.WARN: ru.REVIEW_WARN_DONE,
    review_keys.MUTE: ru.REVIEW_MUTE_DONE,
    review_keys.KICK: ru.REVIEW_KICK_DONE,
    review_keys.BAN: ru.REVIEW_BAN_DONE,
    review_keys.WHITELIST: ru.REVIEW_WHITELIST_DONE,
}


def build_router() -> Router:
    """Роутер callback-ов ручной проверки."""
    router = Router(name="admin")
    # Двойной клик по одной и той же кнопке не должен слать два решения.
    router.callback_query.middleware(CallbackThrottleMiddleware())
    router.callback_query.register(on_review_callback, F.data.startswith("review:"))
    return router


async def on_review_callback(
    callback: CallbackQuery,
    bot: Bot,
    moderation: ModerationService,
    repos: Repositories | Store,
    db: aiosqlite.Connection | None = None,
) -> None:
    """Применить решение админа или модератора и обновить уведомление."""
    parsed = parse_review_callback(callback.data or "")
    user = callback.from_user
    if parsed is None or user is None:
        await _answer(callback, ru.REVIEW_BAD_ACTION, alert=True)
        return

    action, event_id = parsed

    # Чат берём из события: уведомление могло уйти в лог-канал, а права
    # админа нужно проверять именно в том чате, где было сообщение.
    try:
        chat_id = await queue_store_for(repos).get_review_chat(event_id)
    except Exception:
        logger.exception("не удалось определить исходный чат события %s", event_id)
        await _answer(callback, ru.REVIEW_FAILED, alert=True)
        return
    if chat_id is None:
        await _answer(callback, ru.REVIEW_STALE, alert=True)
        await _drop_keyboard(callback)
        return
    # Кнопки нажимают админы Telegram и сотрудники с ролью moderator; auditor только читает.
    if await user_access(bot, chat_id, user.id, staff_for(repos, db)) < Access.MODERATOR:
        await _answer(callback, ru.ADMIN_ONLY, alert=True)
        return

    try:
        resolution = await moderation.resolve_review(event_id, action, moderator_id=user.id)
    except Exception:
        # Сбой БД/Telegram не должен оставлять кнопку «крутиться»: отвечаем
        # алертом, иначе админ думает, что решение принято.
        logger.exception("не удалось применить решение по событию %s", event_id)
        await _answer(callback, ru.REVIEW_FAILED, alert=True)
        return
    if resolution is None:
        await _answer(callback, ru.REVIEW_STALE, alert=True)
        await _drop_keyboard(callback)
        return

    decision = DECISION_TEXTS.get(action, ru.REVIEW_BAD_ACTION)
    if not resolution.applied:
        decision = ru.REVIEW_NO_TARGET
    await _show_decision(callback, resolution.event_id, decision, user.id)


async def _show_decision(
    callback: CallbackQuery,
    event_id: int,
    decision: str,
    user_id: int,
) -> None:
    """Дописать решение к уведомлению и убрать кнопки."""
    text = ru.REVIEW_DONE.format(event_id=event_id, decision=decision, user_id=user_id)
    message = callback.message
    if message is not None and hasattr(message, "edit_text"):
        original = getattr(message, "text", None)
        if original:
            original_html = getattr(message, "html_text", None) or escape(original)
            text = f"{original_html}\n\n{text}"
        try:
            await message.edit_text(text, reply_markup=None)
        except TelegramAPIError:
            # Уведомление могли удалить вручную — решение всё равно принято.
            logger.info("не удалось обновить уведомление события %s", event_id)
    await _answer(callback, decision)


async def _drop_keyboard(callback: CallbackQuery) -> None:
    """Убрать устаревшие кнопки, чтобы по ним не кликали повторно."""
    message = callback.message
    if message is None or not hasattr(message, "edit_reply_markup"):
        return
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        logger.debug("не удалось убрать клавиатуру у уведомления")


async def _answer(callback: CallbackQuery, text: str, *, alert: bool = False) -> None:
    """Ответить на callback, не падая на устаревшем запросе."""
    try:
        await callback.answer(text=text, show_alert=alert)
    except TelegramAPIError:
        logger.debug("callback %s уже неактуален", callback.id)
