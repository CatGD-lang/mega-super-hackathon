"""Исполнитель удаления с сайта: подтверждённый исход и проброс ошибок.

Сети нет: ``FakeBot`` подменяет Bot API и возвращает/бросает заранее
заданное. Проверяем ровно контракт durable-подтверждения: успех только
``True``/точное «message to delete not found», всё остальное — наверх.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)

from app.services.site_action_executor import (
    DeleteOutcome,
    SiteDeleteUnconfirmed,
    execute_site_delete,
)

CHAT_ID = -1001
MESSAGE_ID = 42


class FakeBot:
    """Заглушка Bot API: один вызов ``delete_message`` без токена и сети."""

    def __init__(self, *, result: object = True, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[int, int]] = []

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.calls.append((chat_id, message_id))
        if self.error is not None:
            raise self.error
        return self.result  # type: ignore[return-value]


def bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=SimpleNamespace(), message=message)


async def test_success_returns_deleted() -> None:
    bot = FakeBot(result=True)

    outcome = await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)

    assert outcome is DeleteOutcome.DELETED
    assert outcome == "deleted"
    assert bot.calls == [(CHAT_ID, MESSAGE_ID)]


async def test_absent_message_is_idempotent_success() -> None:
    # Штатный ответ Bot API: 400 с точной причиной «сообщения уже нет».
    bot = FakeBot(error=bad_request("Bad Request: message to delete not found"))

    outcome = await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)

    assert outcome is DeleteOutcome.ALREADY_ABSENT
    assert outcome == "already_absent"


async def test_absent_message_without_prefix_is_recognised() -> None:
    bot = FakeBot(error=bad_request("message to delete not found"))

    outcome = await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)

    assert outcome is DeleteOutcome.ALREADY_ABSENT


async def test_false_response_is_unconfirmed() -> None:
    bot = FakeBot(result=False)

    with pytest.raises(SiteDeleteUnconfirmed):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_none_response_is_unconfirmed() -> None:
    bot = FakeBot(result=None)

    with pytest.raises(SiteDeleteUnconfirmed):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_permissions_error_propagates() -> None:
    error = TelegramForbiddenError(
        method=SimpleNamespace(),
        message="Forbidden: bot is not a member of the channel chat",
    )
    bot = FakeBot(error=error)

    with pytest.raises(TelegramForbiddenError):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_retry_after_propagates() -> None:
    error = TelegramRetryAfter(
        method=SimpleNamespace(),
        message="Flood control exceeded",
        retry_after=7,
    )
    bot = FakeBot(error=error)

    with pytest.raises(TelegramRetryAfter):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_network_error_propagates() -> None:
    error = TelegramNetworkError(method=SimpleNamespace(), message="connection reset")
    bot = FakeBot(error=error)

    with pytest.raises(TelegramNetworkError):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_other_bad_request_propagates() -> None:
    # Похожая 400-я, но причина другая: условный «нет прав на удаление»
    # не должен маскироваться под «сообщения уже нет».
    error = bad_request("Bad Request: message can't be deleted for everyone")
    bot = FakeBot(error=error)

    with pytest.raises(TelegramBadRequest):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_cancellation_propagates() -> None:
    bot = FakeBot(error=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)


async def test_unconfirmed_does_not_leak_api_text() -> None:
    # Сообщение SiteDeleteUnconfirmed не должно цитировать сырой API-ответ.
    bot = FakeBot(result=False)

    with pytest.raises(SiteDeleteUnconfirmed) as caught:
        await execute_site_delete(bot, chat_id=CHAT_ID, message_id=MESSAGE_ID)

    assert "not found" not in str(caught.value)
    assert str(CHAT_ID) in str(caught.value)
