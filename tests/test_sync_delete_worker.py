from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import DeleteMessage

from app.services.sync_delete_worker import SyncDeleteWorker

METHOD = DeleteMessage(chat_id=-100, message_id=23)


@pytest.fixture
def worker():
    bot = SimpleNamespace(id=12, delete_message=AsyncMock(return_value=True))
    queue = Mock()
    queue.claim = AsyncMock(
        return_value=[
            SimpleNamespace(id=1, bot_id=12, lease_id="lease", chat_id=-100, message_id=23)
        ]
    )
    queue.begin_execution = AsyncMock(return_value=True)
    queue.complete = AsyncMock()
    queue.fail = AsyncMock()
    queue.retry = AsyncMock()
    return SyncDeleteWorker(bot, queue)


async def test_send_requires_permit(worker):
    worker.queue.begin_execution.return_value = False
    assert await worker.run_once()
    worker.queue.claim.assert_awaited_once_with(bot_id=12, limit=1)
    worker.queue.begin_execution.assert_awaited_once_with(1, "lease")
    worker.bot.delete_message.assert_not_awaited()


async def test_reject_foreign_claim(worker):
    worker.queue.claim.return_value[0].bot_id = 13
    with pytest.raises(RuntimeError, match="invalid delete queue claim"):
        await worker.run_once()
    worker.queue.begin_execution.assert_not_awaited()
    worker.bot.delete_message.assert_not_awaited()


@pytest.mark.parametrize("absent", [False, True])
async def test_confirmed_result(worker, absent):
    if absent:
        worker.bot.delete_message.side_effect = TelegramBadRequest(
            METHOD, "Bad Request: message to delete not found"
        )
    assert await worker.run_once()
    worker.bot.delete_message.assert_awaited_once_with(chat_id=-100, message_id=23)
    worker.queue.complete.assert_awaited_once_with(
        1, "lease", "already_absent" if absent else "deleted"
    )


async def test_only_definite_flood_rejection_retries(worker):
    worker.bot.delete_message.side_effect = TelegramRetryAfter(METHOD, "private data", 7)
    assert await worker.run_once()
    worker.queue.retry.assert_awaited_once_with(1, "lease", "flood_wait", 7, release_hold=True)
    worker.queue.complete.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "code", "kwargs"),
    [
        (TelegramBadRequest(METHOD, "private data"), "rejected", {"release_hold": True}),
        (TelegramNetworkError(METHOD, "private data"), "network", {}),
        (TimeoutError("private data"), "timeout", {}),
        (RuntimeError("private data"), "internal", {}),
        (None, "unconfirmed", {}),
    ],
)
async def test_unconfirmed_result_never_claims_success(worker, error, code, kwargs):
    worker.bot.delete_message.side_effect = error
    worker.bot.delete_message.return_value = False
    assert await worker.run_once()
    worker.queue.fail.assert_awaited_once_with(1, "lease", code, **kwargs)
    worker.queue.retry.assert_not_awaited()
    worker.queue.complete.assert_not_awaited()
