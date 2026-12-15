"""События членства обычных участников (chat_member): вступил -> seen_users.

События самого бота (``my_chat_member``) обрабатывает ``membership``.
Telegram присылает chat_member только администраторам-ботам и только если
update есть в ``allowed_updates``; main.py берёт его из зарегистрированных
обработчиков, отдельной настройки не нужно.
"""

from __future__ import annotations

import logging

from aiogram import Bot, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.enums import ChatMemberStatus
from aiogram.types import ChatMemberUpdated

from app.db.repositories import Repositories
from app.services.chat_roles import ChatRoleIndex
from app.services.rating import on_join

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.CREATOR,
    ChatMemberStatus.RESTRICTED,
}
# RESTRICTED бывает и у участника, и у ограниченного вышедшего: смотрим is_member.


def _is_member(member: object) -> bool:
    status = getattr(member, "status", None)
    if status == ChatMemberStatus.RESTRICTED:
        return bool(getattr(member, "is_member", False))
    return status in ACTIVE_STATUSES


def build_router() -> Router:
    router = Router(name="members")
    router.chat_member.register(_record_and_pass)
    return router


async def _record_and_pass(event: ChatMemberUpdated, bot: Bot, repos: Repositories) -> None:
    """Записать участника и отдать событие дальше.

    Обработчик без фильтра иначе «съел» бы каждое chat_member, и следующие
    роутеры (режим атаки ``kickall`` в ``lockdown``) его не увидели бы.
    """
    await on_member_update(event, bot, repos)
    raise SkipHandler


async def on_member_update(event: ChatMemberUpdated, bot: Bot, repos: Repositories) -> None:
    user = event.new_chat_member.user
    if user.is_bot or user.id == bot.id:
        return
    joined = _is_member(event.new_chat_member) and not _is_member(event.old_chat_member)
    try:
        await repos.seen_users.touch(
            event.chat.id,
            user.id,
            username=user.username,
            full_name=user.full_name,
            joined=joined,
        )
    except Exception:
        logger.exception("seen_users: не удалось записать %s в чате %s", user.id, event.chat.id)
    if joined and isinstance(repos, Repositories):
        await on_join(repos.seen_users.conn, bot, event.chat.id, user)
    # Роль в чате меняется этим же событием: повышение сразу даёт иммунитет
    # от модерации, понижение — сразу его снимает. Без этого пришлось бы
    # ждать TTL индекса ролей.
    roles = getattr(repos, "chat_roles", None)
    if roles is not None:
        index = ChatRoleIndex(roles)
        if _is_member(event.new_chat_member):
            await index.record_status(
                event.chat.id, user.id, event.new_chat_member.status
            )
        else:
            # Вышел или исключён: админом быть не может, а старую запись
            # «administrator» держать нельзя — сбрасываем её.
            await index.forget(event.chat.id, user.id)
