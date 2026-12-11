"""Откат наказаний бота: ``unmuteall <срок>`` и ``unbanall <срок>``.

Хендлер проверяет права вызова и срок; выборка из ``punishments``, вызовы
Telegram, пометки ``revoked_at`` и журнал — в ``app.services.rollback``.
Хендлеры вешаются на реестр команд декоратором ``@handler``.
"""

from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed
from app.handlers.manual import _moderator_id, _say
from app.services.manual import ManualError
from app.services.rollback import RollbackService, parse_window
from app.texts import rollback as texts


async def _run(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any,
    access: Access | None,
    name: str,
) -> None:
    """Общий ход обеих команд; без срока — подсказка с примером."""
    if not await ensure_allowed(message, bot, get_spec(name), access):
        return
    usage = texts.ROLLBACK_MUTE_USAGE if name == "unmuteall" else texts.ROLLBACK_BAN_USAGE
    try:
        window = parse_window(command.args)
    except ManualError as exc:
        await _say(message, moderation, exc.text)
        return
    if window is None:
        await _say(message, moderation, usage)
        return
    service = RollbackService(bot, repos)
    rollback = service.unmute_all if name == "unmuteall" else service.unban_all
    result = await rollback(message.chat.id, window, moderator_id=_moderator_id(message))
    await _say(message, moderation, result.text)


@handler("unmuteall")
async def cmd_unmuteall(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``unmuteall <срок>``: снять муты, которые бот выдал за этот срок."""
    await _run(message, command, bot, repos, moderation, access, "unmuteall")


@handler("unbanall")
async def cmd_unbanall(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``unbanall <срок>``: разбанить тех, кого бот забанил за этот срок."""
    await _run(message, command, bot, repos, moderation, access, "unbanall")


@handler("rollback")
async def cmd_rollback(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``rollback <срок>``: снять и муты, и баны бота за этот срок."""
    if not await ensure_allowed(message, bot, get_spec("rollback"), access):
        return
    try:
        window = parse_window(command.args)
    except ManualError as exc:
        await _say(message, moderation, exc.text)
        return
    if window is None:
        await _say(message, moderation, texts.ROLLBACK_USAGE)
        return
    service = RollbackService(bot, repos)
    result = await service.rollback_all(
        message.chat.id, window, moderator_id=_moderator_id(message)
    )
    await _say(message, moderation, result.text)
