"""Авто-удаление служебных сообщений бота: без реального ожидания."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aiogram.exceptions import TelegramAPIError

from app.services.actions import ActionKind, ModerationAction
from app.services.telegram_executor import TelegramActionExecutor
from app.utils.settings import DEFAULT_NOTICE_TTL, load_settings

CHAT_ID = -1001
LOG_CHAT_ID = -2002
SENT_ID = 555


class FakeBot:
    def __init__(self, *, fail_delete: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self.fail_delete = fail_delete
        self.next_id = SENT_ID

    async def send_message(self, chat_id: int, text: str, **kwargs: object) -> object:
        self.calls.append(("send", chat_id, text))
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.calls.append(("delete", chat_id, message_id))
        if self.fail_delete is not None:
            raise self.fail_delete


class FakeSleep:
    """Подменяет asyncio.sleep: запоминает задержки и ждёт сигнала теста."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.gate = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        await self.gate.wait()


def telegram_error() -> TelegramAPIError:
    return TelegramAPIError(method=SimpleNamespace(), message="message to delete not found")


def notify(**overrides: object) -> ModerationAction:
    values: dict[str, object] = {
        "kind": ActionKind.NOTIFY_ADMINS,
        "chat_id": CHAT_ID,
        "text": "предупреждение",
    }
    values.update(overrides)
    return ModerationAction(**values)  # type: ignore[arg-type]


def make(
    ttl: int = 60, bot: FakeBot | None = None
) -> tuple[TelegramActionExecutor, FakeBot, FakeSleep]:
    bot = bot or FakeBot()
    sleep = FakeSleep()
    executor = TelegramActionExecutor(bot, notice_ttl=ttl, sleep=sleep)  # type: ignore[arg-type]
    return executor, bot, sleep


async def drain(executor: TelegramActionExecutor) -> None:
    await asyncio.gather(*tuple(executor._tasks))


async def test_notice_deleted_after_ttl() -> None:
    executor, bot, sleep = make(ttl=42)
    await executor.execute(notify())
    await asyncio.sleep(0)

    assert sleep.delays == [42]
    assert ("delete", CHAT_ID, SENT_ID + 1) not in bot.calls  # ещё не прошло TTL

    sleep.gate.set()
    await drain(executor)
    assert bot.calls[-1] == ("delete", CHAT_ID, SENT_ID + 1)
    assert not executor._tasks


async def test_zero_ttl_disables_scheduling() -> None:
    executor, bot, sleep = make(ttl=0)
    await executor.execute(notify())

    assert not executor._tasks
    assert sleep.delays == []
    assert [call[0] for call in bot.calls] == ["send"]


async def test_log_channel_notice_is_kept() -> None:
    executor, bot, sleep = make()
    await executor.execute(notify(log_channel_id=LOG_CHAT_ID))

    assert not executor._tasks
    assert bot.calls == [("send", LOG_CHAT_ID, "предупреждение")]


async def test_help_reply_is_deleted_too() -> None:
    executor, bot, sleep = make()
    await executor.execute(notify(kind=ActionKind.SEND_HELP))
    sleep.gate.set()
    await drain(executor)

    assert bot.calls[-1] == ("delete", CHAT_ID, SENT_ID + 1)


async def test_telegram_error_on_delete_is_swallowed() -> None:
    executor, bot, sleep = make(bot=FakeBot(fail_delete=telegram_error()))
    await executor.execute(notify())
    sleep.gate.set()

    results = await asyncio.gather(*tuple(executor._tasks), return_exceptions=True)
    assert results == [None]
    assert not executor._tasks


async def test_unexpected_error_does_not_leak_from_task() -> None:
    executor, bot, sleep = make(bot=FakeBot(fail_delete=RuntimeError("boom")))
    await executor.execute(notify())
    sleep.gate.set()

    results = await asyncio.gather(*tuple(executor._tasks), return_exceptions=True)
    assert results == [None]


async def test_close_cancels_pending_without_delete() -> None:
    executor, bot, sleep = make()
    await executor.execute(notify())
    await executor.execute(notify())
    await asyncio.sleep(0)
    assert len(executor._tasks) == 2

    await executor.close()

    assert not executor._tasks
    assert all(call[0] != "delete" for call in bot.calls)


async def test_no_scheduling_after_close() -> None:
    executor, bot, sleep = make()
    await executor.close()
    await executor.execute(notify())

    assert not executor._tasks
    assert sleep.delays == []


async def test_each_notice_gets_own_task() -> None:
    executor, bot, sleep = make()
    await executor.execute(notify())
    await executor.execute(notify())
    sleep.gate.set()
    await drain(executor)

    deleted = [call[2] for call in bot.calls if call[0] == "delete"]
    assert sorted(deleted) == [SENT_ID + 1, SENT_ID + 2]


def test_settings_notice_ttl() -> None:
    module = SimpleNamespace(BOT_TOKEN="123:abc", ALLOWED_CHAT_IDS=[CHAT_ID])

    assert load_settings(module, env={}).notice_ttl == DEFAULT_NOTICE_TTL == 60
    assert load_settings(module, env={"NOTICE_TTL": "0"}).notice_ttl == 0
    module.NOTICE_TTL = 15
    assert load_settings(module, env={"NOTICE_TTL": "99"}).notice_ttl == 15
    module.NOTICE_TTL = 0
    assert load_settings(module, env={"NOTICE_TTL": "99"}).notice_ttl == 0
