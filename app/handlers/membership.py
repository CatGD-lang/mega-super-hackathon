"""События членства самого бота: добавлен в чат / удалён из чата."""

from __future__ import annotations

import logging
from typing import Protocol

from aiogram import Bot, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatMemberUpdated

from app.db.contract.errors import ContractError
from app.db.contract.protocol import ChatLinker, ChatStore
from app.services.feed import GROUP_TYPES, chat_type_of, mark_feed_group
from app.texts import ru

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}
INACTIVE_STATUSES = {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}


class MembershipRepositories(Protocol):
    @property
    def chats(self) -> ChatStore: ...


def build_router() -> Router:
    router = Router(name="membership")
    router.my_chat_member.register(on_bot_membership)
    return router


async def on_bot_membership(
    event: ChatMemberUpdated,
    bot: Bot,
    repos: MembershipRepositories,
    portal_store: ChatLinker,
) -> None:
    if event.new_chat_member.user.id != bot.id:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    if new_status in ACTIVE_STATUSES and old_status not in ACTIVE_STATUSES:
        chat = await repos.chats.get_or_create(event.chat.id, title=event.chat.title)
        if not chat.enabled:
            await repos.chats.update(event.chat.id, enabled=True)
        # Чат принадлежит организации того, кто добавил бота. Если организации
        # ещё нет, запоминаем автора: create_org привяжет такие чаты задним числом.
        adder = event.from_user
        if adder is not None and not adder.is_bot:
            try:
                await portal_store.link_chat(event.chat.id, adder.id)
            except ContractError:
                logger.exception("не удалось привязать чат %s к организации", event.chat.id)
        # Демо-лента: чтобы в ленте появились и пустые группы, тип чата
        # доказывается сразу после привязки к организации. SQLite-демо —
        # единственный бэкенд рантайма бота; у PG-порта нет ``conn``, и его
        # схему этот код не трогает.
        if chat_type_of(event.chat) in GROUP_TYPES:
            conn = getattr(portal_store, "conn", None)
            if conn is not None:
                await mark_feed_group(conn, event.chat.id)
        try:
            await bot.send_message(event.chat.id, ru.BOT_ADDED.format(chat_id=event.chat.id))
        except TelegramAPIError:
            logger.warning("не удалось отправить приветствие в чат %s", event.chat.id)

    elif new_status in INACTIVE_STATUSES and old_status in ACTIVE_STATUSES:
        if await repos.chats.get(event.chat.id) is not None:
            await repos.chats.update(event.chat.id, enabled=False)
        logger.info("бот удалён из чата %s, модерация выключена", event.chat.id)
