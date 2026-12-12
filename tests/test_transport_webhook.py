"""Webhook-транспорт: секрет, дедуп, маршрутизация по шардам, порядок и параллелизм.

Тесты быстрые, без сети и без aiogram-диспетчера. Дедуп на SQL проверяется на
in-memory aiosqlite с локальной схемой ``update_dedup`` (как в ``db/pg/schema.sql``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiosqlite
import pytest

from app.transport.dedup import MemoryDedup, SqlDedup
from app.transport.shards import ShardRouter
from app.transport.webhook import (
    ACCEPTED,
    DUPLICATE,
    INVALID,
    REJECTED,
    UNAUTHORIZED,
    UpdateEnvelope,
    WebhookReceiver,
    parse_update,
    verify_secret,
)

BOT = 11


def message_update(update_id: int, chat_id: int) -> dict[str, Any]:
    """Апдейт с обычным сообщением в чате."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": 100 + update_id,
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": "group"},
            "from": {"id": 42, "is_bot": False, "first_name": "Тест"},
            "text": "привет",
        },
    }


def callback_update(update_id: int, chat_id: int | None) -> dict[str, Any]:
    """Апдейт с нажатием inline-кнопки; ``chat_id=None`` — без сообщения."""
    payload: dict[str, Any] = {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": 7, "is_bot": False, "first_name": "Кнопка"},
            "data": "approve:1",
        },
    }
    if chat_id is not None:
        payload["callback_query"]["message"] = {
            "message_id": 5,
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": "group"},
        }
    return payload


# --- секрет -------------------------------------------------------------------


def test_verify_secret_ok_bad_missing() -> None:
    assert verify_secret("s3cr3t", "s3cr3t") is True
    assert verify_secret("nope", "s3cr3t") is False
    assert verify_secret(None, "s3cr3t") is False
    assert verify_secret("", "s3cr3t") is False


def test_verify_secret_dev_mode_when_not_set() -> None:
    assert verify_secret(None, None) is True
    assert verify_secret("что угодно", None) is True


# --- парсинг ------------------------------------------------------------------


def test_parse_update_message() -> None:
    env = parse_update(BOT, message_update(100, -500))
    assert env.bot_id == BOT
    assert env.update_id == 100
    assert env.chat_id == -500
    assert env.payload["update_id"] == 100


def test_parse_update_callback_query() -> None:
    env = parse_update(BOT, callback_update(101, -500))
    assert env.update_id == 101
    assert env.chat_id == -500


def test_parse_update_callback_without_message() -> None:
    env = parse_update(BOT, callback_update(102, None))
    assert env.chat_id is None


def test_parse_update_missing_update_id_raises() -> None:
    with pytest.raises(ValueError):
        parse_update(BOT, {"message": {"chat": {"id": 1}}})


# --- обработка WebhookReceiver ------------------------------------------------


async def test_handle_unauthorized() -> None:
    receiver = WebhookReceiver(ShardRouter(1), MemoryDedup(), secret="s3cr3t")
    result = await receiver.handle(BOT, message_update(1, 1), "wrong")
    assert result.status == UNAUTHORIZED
    assert result.shard is None


async def test_handle_accepted_then_duplicate() -> None:
    router = ShardRouter(4)
    receiver = WebhookReceiver(router, MemoryDedup(), secret="s3cr3t")

    first = await receiver.handle(BOT, message_update(200, 100), "s3cr3t")
    assert first.status == ACCEPTED
    assert first.shard == 100 % 4

    second = await receiver.handle(BOT, message_update(200, 100), "s3cr3t")
    assert second.status == DUPLICATE
    assert second.shard is None


async def test_handle_invalid_update() -> None:
    receiver = WebhookReceiver(ShardRouter(1), MemoryDedup(), secret=None)
    result = await receiver.handle(BOT, {"no_update_id": True}, None)
    assert result.status == INVALID


async def test_handle_rejected_rolls_back_dedup() -> None:
    router = ShardRouter(1, queue_size=1)
    dedup = MemoryDedup()
    receiver = WebhookReceiver(router, dedup, secret=None)

    assert (await receiver.handle(BOT, message_update(1, 50), None)).status == ACCEPTED
    assert (await receiver.handle(BOT, message_update(2, 50), None)).status == REJECTED

    # При отказе отметка снята — апдейт снова считается новым (повтор не потерян).
    assert await dedup.check_and_mark(BOT, 2, ttl=3600) is True


# --- маршрутизация по шардам --------------------------------------------------


def test_shard_index_is_stable_and_chat_based() -> None:
    router = ShardRouter(5)
    env = UpdateEnvelope(bot_id=BOT, update_id=9, chat_id=123, payload={})
    assert router.shard_index(env) == 123 % 5

    # Тот же чат при другом update_id — тот же шард.
    same_chat = UpdateEnvelope(bot_id=BOT, update_id=999, chat_id=123, payload={})
    assert router.shard_index(same_chat) == router.shard_index(env)


def test_shard_index_for_chatless_uses_update_id() -> None:
    router = ShardRouter(5)
    env = UpdateEnvelope(bot_id=BOT, update_id=77, chat_id=None, payload={})
    assert router.shard_index(env) == 77 % 5


async def test_order_within_chat_preserved() -> None:
    router = ShardRouter(3)
    processed: list[int] = []
    all_done = asyncio.Event()

    async def handler(env: UpdateEnvelope) -> None:
        processed.append(env.update_id)
        if len(processed) == 5:
            all_done.set()

    await router.start(handler)
    try:
        chat = 2000  # все апдейты одного чата -> один шард -> один воркер
        for update_id in range(5):
            assert await router.submit(UpdateEnvelope(BOT, update_id, chat, {}))
        await asyncio.wait_for(all_done.wait(), timeout=2)
    finally:
        await router.stop()

    assert processed == [0, 1, 2, 3, 4]
    assert router.stats()["processed"] == 5


async def test_shards_run_in_parallel() -> None:
    router = ShardRouter(2)
    started = 0
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def handler(env: UpdateEnvelope) -> None:
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await release.wait()

    await router.start(handler)
    try:
        left = UpdateEnvelope(BOT, 1, 0, {})  # 0 % 2 == 0
        right = UpdateEnvelope(BOT, 2, 1, {})  # 1 % 2 == 1
        assert router.shard_index(left) != router.shard_index(right)
        await router.submit(left)
        await router.submit(right)
        # Оба обработчика вошли до снятия блокировки -> шарды работают параллельно.
        await asyncio.wait_for(both_started.wait(), timeout=2)
    finally:
        release.set()
        await router.stop()

    assert started == 2


async def test_submit_returns_false_on_overflow() -> None:
    router = ShardRouter(1, queue_size=2)
    assert await router.submit(UpdateEnvelope(BOT, 1, 10, {})) is True
    assert await router.submit(UpdateEnvelope(BOT, 2, 10, {})) is True
    # Очередь шарда полна, воркеров нет -> backpressure.
    assert await router.submit(UpdateEnvelope(BOT, 3, 10, {})) is False


# --- дедупликация -------------------------------------------------------------


CREATE_DEDUP = """
CREATE TABLE update_dedup (
    bot_id     INTEGER NOT NULL,
    update_id  INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (bot_id, update_id)
)
"""


async def _dedup_conn() -> aiosqlite.Connection:
    conn = await aiosqlite.connect(":memory:")
    await conn.execute(CREATE_DEDUP)
    await conn.commit()
    return conn


async def test_memory_dedup_ttl() -> None:
    clock = {"t": 100.0}
    store = MemoryDedup(clock=lambda: clock["t"])
    assert await store.check_and_mark(BOT, 1, ttl=60) is True
    assert await store.check_and_mark(BOT, 1, ttl=60) is False
    clock["t"] = 161.0  # больше TTL — снова новый
    assert await store.check_and_mark(BOT, 1, ttl=60) is True


async def test_sql_dedup_aiosqlite() -> None:
    conn = await _dedup_conn()
    try:
        store = SqlDedup(conn)
        assert await store.check_and_mark(BOT, 500, ttl=3600) is True
        assert await store.check_and_mark(BOT, 500, ttl=3600) is False
        # У другого бота свой ключ — апдейт новый.
        assert await store.check_and_mark(BOT + 1, 500, ttl=3600) is True
    finally:
        await conn.close()


async def test_sql_dedup_ttl_expiry() -> None:
    conn = await _dedup_conn()
    clock = {"t": 1000.0}
    try:
        store = SqlDedup(conn, clock=lambda: clock["t"])
        assert await store.check_and_mark(BOT, 1, ttl=10) is True
        clock["t"] = 1005.0
        assert await store.check_and_mark(BOT, 1, ttl=10) is False
        clock["t"] = 1011.0  # старше TTL -> запись протухла, апдейт новый
        assert await store.check_and_mark(BOT, 1, ttl=10) is True
    finally:
        await conn.close()


async def test_sql_dedup_unmark() -> None:
    conn = await _dedup_conn()
    try:
        store = SqlDedup(conn)
        assert await store.check_and_mark(BOT, 9, ttl=3600) is True
        await store.unmark(BOT, 9)
        assert await store.check_and_mark(BOT, 9, ttl=3600) is True
    finally:
        await conn.close()


# --- сэмплирование WARNING при перегрузке -------------------------------------


async def test_overflow_warning_is_sampled(caplog: pytest.LogCaptureFixture) -> None:
    """Первый отказ логируется сразу, дальше — каждый сотый, с итогом.

    Иначе массовая перегрузка (тысячи 503) заливает лог строками, в которых не
    видно ничего: счётчик отказов важнее, чем запись на каждый.
    """
    receiver = WebhookReceiver(ShardRouter(1, queue_size=1), MemoryDedup(), secret="s3cr3t")
    caplog.set_level(logging.WARNING, logger="app.transport.webhook")

    # Очередь на 1 и нет воркеров: первый апдейт занимает её, остальные — 503.
    statuses = [
        (await receiver.handle(BOT, message_update(i, 50), "s3cr3t")).status for i in range(251)
    ]
    assert statuses[0] == ACCEPTED
    assert statuses.count(REJECTED) == 250

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 3  # отказы №1, №100 и №200
    assert "и ещё 99 отклонённых" in warnings[1].getMessage()
    assert "всего 200 отказов" in warnings[2].getMessage()
    assert "и ещё 100 отклонённых" in warnings[2].getMessage()
