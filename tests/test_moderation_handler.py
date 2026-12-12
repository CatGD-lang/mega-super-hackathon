"""Хендлер модерации: сборка запроса из сообщения и фильтр чатов."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from aiogram.enums import MessageEntityType
from aiogram.types import (
    Chat,
    MessageEntity,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    User,
)

from app.filters.chat import SupportedChatFilter
from app.handlers.moderation import on_edited_message, on_message
from app.services.moderation import ModerationRequest
from app.utils.settings import Settings

CHAT_ID = -1001
USER_ID = 7
MESSAGE_ID = 42


class FakeModeration:
    def __init__(self) -> None:
        self.requests: list[ModerationRequest] = []

    async def handle(self, request: ModerationRequest) -> None:
        self.requests.append(request)


class FakeChats:
    def __init__(self, enabled: bool = True, present: bool = True) -> None:
        self.enabled = enabled
        self.present = present
        self.asked: list[int] = []

    async def get(self, chat_id: int) -> object | None:
        self.asked.append(chat_id)
        if not self.present:
            return None
        return SimpleNamespace(enabled=self.enabled)


class FakeRepos:
    def __init__(self, enabled: bool = True, present: bool = True) -> None:
        self.chats = FakeChats(enabled, present)


def make_message(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "chat": SimpleNamespace(id=CHAT_ID, type="supergroup"),
        "message_id": MESSAGE_ID,
        "text": "Привет",
        "caption": None,
        "from_user": SimpleNamespace(id=USER_ID, username="tester", full_name="Тест Тестов"),
        "entities": (),
        "caption_entities": (),
        "forward_origin": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_new_message_is_converted_to_request() -> None:
    service = FakeModeration()
    await on_message(make_message(), service)  # type: ignore[arg-type]

    request = service.requests[0]
    assert (request.chat_id, request.message_id, request.user_id) == (
        CHAT_ID,
        MESSAGE_ID,
        USER_ID,
    )
    assert request.text == "Привет"
    assert request.username == "tester"
    assert request.is_edit is False


async def test_caption_and_hidden_link_entity() -> None:
    service = FakeModeration()
    entity = MessageEntity(
        type="text_link",
        offset=0,
        length=5,
        url="https://example.com/hidden",
    )
    message = make_message(
        text=None,
        caption="Смотри сюда",
        entities=None,
        caption_entities=(entity,),
    )
    await on_message(message, service)  # type: ignore[arg-type]

    request = service.requests[0]
    assert request.text == "Смотри сюда"
    assert request.urls == ("https://example.com/hidden",)
    assert request.entities[0]["type"] == MessageEntityType.TEXT_LINK.value


async def test_edited_message_sets_flag() -> None:
    service = FakeModeration()
    await on_edited_message(make_message(), service)  # type: ignore[arg-type]

    assert service.requests[0].is_edit is True


async def test_forward_origin_channel_is_mapped() -> None:
    service = FakeModeration()
    origin = MessageOriginChannel(
        type="channel",
        date=datetime.now(UTC),
        chat=Chat(id=-1009, type="channel", title="Канал", username="channel"),
        message_id=5,
    )
    await on_message(make_message(forward_origin=origin), service)  # type: ignore[arg-type]

    request = service.requests[0]
    assert request.forwarded == {
        "forward_from_chat": {"id": -1009, "title": "Канал", "username": "channel"}
    }
    assert request.forward_from == "channel"


async def test_hidden_forward_sender_is_mapped() -> None:
    service = FakeModeration()
    origin = MessageOriginHiddenUser(
        type="hidden_user",
        date=datetime.now(UTC),
        sender_user_name="Аноним",
    )
    await on_message(make_message(forward_origin=origin), service)  # type: ignore[arg-type]

    assert service.requests[0].forwarded == {"forward_sender_name": "Аноним"}


async def test_plain_message_has_no_forward_source() -> None:
    """Устаревшие forward_from* не читаются: источник берём только из forward_origin."""
    service = FakeModeration()
    message = make_message()
    message.forward_from_chat = SimpleNamespace(id=-1009, title="Канал", username="channel")
    message.forward_from = SimpleNamespace(id=1, username="someone")

    await on_message(message, service)  # type: ignore[arg-type]

    assert service.requests[0].forwarded is None
    assert service.requests[0].forward_from is None


async def test_trusted_bot_id_comes_from_bot_not_payload() -> None:
    """``bot_id`` — идентификатор доверенного ``Bot``, а не поле апдейта."""
    service = FakeModeration()
    message = make_message(via_bot=SimpleNamespace(id=111, username="spammer_bot"))

    await on_message(message, service, bot=SimpleNamespace(id=777))  # type: ignore[arg-type]

    assert service.requests[0].bot_id == 777


async def test_trusted_bot_id_defaults_to_none() -> None:
    service = FakeModeration()

    await on_message(make_message(), service)  # type: ignore[arg-type]

    assert service.requests[0].bot_id is None


async def test_forward_origin_user_is_mapped() -> None:
    service = FakeModeration()
    origin = MessageOriginUser(
        type="user",
        date=datetime.now(UTC),
        sender_user=User(id=4242, is_bot=False, first_name="Иван", username="ivan"),
    )
    await on_message(make_message(forward_origin=origin), service)  # type: ignore[arg-type]

    assert service.requests[0].forwarded == {"forward_from": {"id": 4242, "username": "ivan"}}


async def test_forward_origin_chat_is_mapped() -> None:
    service = FakeModeration()
    origin = MessageOriginChat(
        type="chat",
        date=datetime.now(UTC),
        sender_chat=Chat(id=-100555, type="group", title="Группа", username="grp"),
    )
    await on_message(make_message(forward_origin=origin), service)  # type: ignore[arg-type]

    assert service.requests[0].forwarded == {
        "forward_from_chat": {"id": -100555, "title": "Группа", "username": "grp"}
    }


async def test_supported_chat_filter() -> None:
    settings = Settings(bot_token="1:x", allowed_chat_ids=())
    repos = FakeRepos()
    chat_filter = SupportedChatFilter()

    assert await chat_filter(make_message(), settings, repos) is True  # type: ignore[arg-type]

    private = make_message(chat=SimpleNamespace(id=1, type="private"))
    assert await chat_filter(private, settings, repos) is False  # type: ignore[arg-type]

    disabled = FakeRepos(enabled=False)
    assert await chat_filter(make_message(), settings, disabled) is False  # type: ignore[arg-type]


async def test_messages_from_bots_are_skipped() -> None:
    """Петля: бот не должен модерировать сообщения других ботов и свои."""
    settings = Settings(bot_token="1:x", allowed_chat_ids=())
    chat_filter = SupportedChatFilter()
    bot_message = make_message(
        from_user=SimpleNamespace(id=999, username="helper", full_name="Bot", is_bot=True)
    )

    assert await chat_filter(bot_message, settings, FakeRepos()) is False  # type: ignore[arg-type]


async def test_allowed_chat_ids_restrict_processing() -> None:
    settings = Settings(bot_token="1:x", allowed_chat_ids=(-2002,))
    chat_filter = SupportedChatFilter()

    assert (
        await chat_filter(make_message(), settings, FakeRepos())  # type: ignore[arg-type]
        is False
    )


async def test_unregistered_chat_is_skipped() -> None:
    settings = Settings(bot_token="1:x", allowed_chat_ids=())
    chat_filter = SupportedChatFilter()

    assert (
        await chat_filter(make_message(), settings, FakeRepos(present=False))  # type: ignore[arg-type]
        is False
    )
