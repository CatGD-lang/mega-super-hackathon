"""Хендлеры модерации: новые, изменённые и подписанные сообщения.

Хендлер только собирает ``ModerationRequest`` из объекта Telegram. Все
решения принимает ``ModerationService``, поэтому здесь нет ни порогов, ни
работы с БД, ни текстов наказаний.
"""

from __future__ import annotations

from collections.abc import Iterable

from aiogram import Bot, F, Router
from aiogram.enums import MessageEntityType
from aiogram.types import (
    Message,
    MessageEntity,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
)

from app.db.event_provenance import trusted_bot_id
from app.filters.chat import SupportedChatFilter
from app.services.chat_roles import sender_is_chat_admin
from app.services.moderation import ModerationRequest, ModerationService


def build_router() -> Router:
    """Роутер модерации: текст, подписи и медиа без подписи."""
    router = Router(name="moderation")
    # Медиа без текста (фото, стикер, видео, файл) тоже проверяется:
    # иначе спам картинкой и пересылка из запрещённого канала проходили
    # мимо фильтра. Служебные сообщения (вступления, пины) не входят.
    content = (
        F.text
        | F.caption
        | F.photo
        | F.video
        | F.document
        | F.animation
        | F.audio
        | F.voice
        | F.video_note
        | F.sticker
        | F.poll
        | F.venue
        | F.contact
        | F.dice
    )
    router.message.register(on_message, SupportedChatFilter(), content)
    router.edited_message.register(on_edited_message, SupportedChatFilter(), content)
    return router


async def on_message(
    message: Message,
    moderation: ModerationService,
    seen_user_is_new: bool = False,
    bot: Bot | None = None,
    repos: object | None = None,
) -> None:
    """Обработать новое сообщение.

    ``seen_user_is_new`` выставляет ``SeenUsersMiddleware``: оно говорит,
    что автор пишет в этот чат впервые (для политики первого сообщения).
    ``bot`` кладёт диспетчер: это доверенный источник ``Bot.id`` для
    provenance события, payload апдейта для этого не читается. ``repos`` —
    хранилище индекса ролей: по нему определяется, админ ли автор.
    """
    await moderation.handle(
        _build_request(
            message,
            is_edit=False,
            is_first_message=seen_user_is_new,
            bot_id=trusted_bot_id(bot),
            sender_is_admin=await _sender_is_admin(bot, message, repos),
        )
    )


async def on_edited_message(
    message: Message,
    moderation: ModerationService,
    bot: Bot | None = None,
    repos: object | None = None,
) -> None:
    """Обработать изменённое сообщение с учётом ``chats.edit_policy``."""
    await moderation.handle(
        _build_request(
            message,
            is_edit=True,
            bot_id=trusted_bot_id(bot),
            sender_is_admin=await _sender_is_admin(bot, message, repos),
        )
    )


async def _sender_is_admin(
    bot: Bot | None,
    message: Message,
    repos: object | None,
) -> bool:
    """Админ ли автор; нет доступа к индексу — считаем, что нет (fail-closed).

    Хранилища может не быть (прямой вызов в тестах, усечённая подмена
    репозиториев): тогда срабатывает только то, что Telegram сообщил сам
    (анонимный админ), а обычный участник остаётся обычным участником.
    """
    roles = getattr(repos, "chat_roles", None)
    return await sender_is_chat_admin(bot, message, roles)


def _build_request(
    message: Message,
    *,
    is_edit: bool,
    is_first_message: bool = False,
    bot_id: int | None = None,
    sender_is_admin: bool = False,
) -> ModerationRequest:
    text = message.text or message.caption or ""
    user = message.from_user
    forwarded = _forwarded(message)

    return ModerationRequest(
        chat_id=message.chat.id,
        message_id=message.message_id,
        user_id=user.id if user else None,
        text=text,
        urls=_entity_urls(_entities(message)),
        forwarded=forwarded,
        entities=_entity_dicts(_entities(message)),
        forward_from=_forward_username(forwarded),
        author_name=user.full_name if user else None,
        username=user.username if user else None,
        is_first_message=is_first_message,
        is_edit=is_edit,
        bot_id=bot_id,
        sender_is_admin=sender_is_admin,
    )


def _entities(message: Message) -> tuple[MessageEntity, ...]:
    entities: list[MessageEntity] = list(message.entities or ())
    entities.extend(message.caption_entities or ())
    return tuple(entities)


def _entity_urls(entities: Iterable[MessageEntity]) -> tuple[str, ...]:
    """Скрытые адреса из ``text_link``: видимый текст может быть обманкой."""
    urls: list[str] = []
    for entity in entities:
        if entity.type == MessageEntityType.TEXT_LINK and entity.url:
            urls.append(entity.url)
    return tuple(urls)


def _entity_dicts(entities: Iterable[MessageEntity]) -> tuple[dict, ...]:
    """Упрощённое представление сущностей для будущих детекторов."""
    return tuple(
        {
            "type": str(entity.type),
            "offset": entity.offset,
            "length": entity.length,
            "url": entity.url,
        }
        for entity in entities
    )


def _forwarded(message: Message) -> dict | None:
    """Источник пересылки в формате, который ждёт ``forwarded``-детектор.

    Используется только ``forward_origin``: поля ``forward_from*`` в Bot API
    устарели с версии 7.0, aiogram помечает их deprecated, и Telegram их уже
    не присылает.
    """
    origin = message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return _chat_source(origin.chat)
    if isinstance(origin, MessageOriginChat):
        return _chat_source(origin.sender_chat)
    if isinstance(origin, MessageOriginUser):
        return {"forward_from": _user_source(origin.sender_user)}
    if isinstance(origin, MessageOriginHiddenUser):
        return {"forward_sender_name": origin.sender_user_name}
    return None


def _chat_source(chat: object) -> dict:
    return {
        "forward_from_chat": {
            "id": getattr(chat, "id", None),
            "title": getattr(chat, "title", None),
            "username": getattr(chat, "username", None),
        }
    }


def _user_source(user: object) -> dict:
    return {
        "id": getattr(user, "id", None),
        "username": getattr(user, "username", None),
    }


def _forward_username(forwarded: dict | None) -> str | None:
    if not forwarded:
        return None
    for key in ("forward_from_chat", "forward_from"):
        value = forwarded.get(key)
        if isinstance(value, dict) and value.get("username"):
            return str(value["username"])
    return None
