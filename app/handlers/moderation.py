"""Хендлеры модерации: новые, изменённые и подписанные сообщения.

Хендлер только собирает ``ModerationRequest`` из объекта Telegram. Все
решения принимает ``ModerationService``, поэтому здесь нет ни порогов, ни
работы с БД, ни текстов наказаний.
"""

from __future__ import annotations

from collections.abc import Iterable

from aiogram import F, Router
from aiogram.enums import MessageEntityType
from aiogram.types import (
    Message,
    MessageEntity,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
)

from app.filters.chat import SupportedChatFilter
from app.services.moderation import ModerationRequest, ModerationService


def build_router() -> Router:
    """Роутер модерации: текст и подписи к медиа."""
    router = Router(name="moderation")
    router.message.register(on_message, SupportedChatFilter(), F.text | F.caption)
    router.edited_message.register(on_edited_message, SupportedChatFilter(), F.text | F.caption)
    return router


async def on_message(message: Message, moderation: ModerationService) -> None:
    """Обработать новое сообщение."""
    await moderation.handle(_build_request(message, is_edit=False))


async def on_edited_message(message: Message, moderation: ModerationService) -> None:
    """Обработать изменённое сообщение с учётом ``chats.edit_policy``."""
    await moderation.handle(_build_request(message, is_edit=True))


def _build_request(message: Message, *, is_edit: bool) -> ModerationRequest:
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
        # Политика первого сообщения требует учёта уже виденных авторов;
        # отметки появятся вместе с отдельной таблицей на следующем шаге.
        is_first_message=False,
        is_edit=is_edit,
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
    """Источник пересылки в формате, который ждёт ``forwarded``-детектор."""
    origin = message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return _chat_source(origin.chat)
    if isinstance(origin, MessageOriginChat):
        return _chat_source(origin.sender_chat)
    if isinstance(origin, MessageOriginUser):
        return {"forward_from": _user_source(origin.sender_user)}
    if isinstance(origin, MessageOriginHiddenUser):
        return {"forward_sender_name": origin.sender_user_name}

    # Старые поля aiogram: нужны для совместимости и офлайн-тестов.
    if message.forward_from_chat is not None:
        return _chat_source(message.forward_from_chat)
    if message.forward_from is not None:
        return {"forward_from": _user_source(message.forward_from)}
    if message.forward_sender_name:
        return {"forward_sender_name": message.forward_sender_name}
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
