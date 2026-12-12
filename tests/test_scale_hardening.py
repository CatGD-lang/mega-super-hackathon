"""Надёжность транспорта и очереди под нагрузкой (долги отчётов R4/H5).

Здесь собраны узкие, но важные свойства, которые легко потерять при
рефакторинге:

* webhook без секрета в проде отклоняется (fail-closed), а warning пишется
  один раз на процесс;
* ``SqlDedup`` умеет батч-коммит и всегда фиксирует ``unmark``/``flush``;
* ``ShardRouter.stop`` не зависает на полной очереди и зависшем обработчике;
* ``ActionQueue.requeue_dead`` возвращает действия из DLQ.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.services.action_queue import Action, ActionQueue, RatePolicy
from app.transport import webhook as webhook_module
from app.transport.dedup import SqlDedup
from app.transport.shards import ShardRouter
from app.transport.webhook import UNAUTHORIZED, WebhookReceiver, verify_secret


class _Cursor:
    rowcount = 1

    async def fetchone(self) -> None:
        return None


class _FakeConn:
    """Минимальное соединение для ``SqlDedup``: считает коммиты."""

    def __init__(self) -> None:
        self.commits = 0
        self.statements: list[str] = []

    async def execute(self, sql: str, _params: Any = None) -> _Cursor:
        self.statements.append(sql)
        return _Cursor()

    async def commit(self) -> None:
        self.commits += 1


# --- webhook secret ---------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_warning() -> None:
    webhook_module._warned_no_secret = False


def test_prod_without_secret_rejects_updates() -> None:
    """``SHIELD_ENV=prod`` без секрета — fail-closed, а не «принимаем всех»."""
    assert verify_secret("anything", None, require=True) is False


def test_prod_without_secret_logs_error_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("ERROR", logger="app.transport.webhook"):
        assert verify_secret(None, None, require=True) is False
        assert verify_secret(None, None, require=True) is False
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1


def test_dev_without_secret_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="app.transport.webhook"):
        assert verify_secret(None, None) is True
        assert verify_secret(None, None) is True
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1


def test_receiver_requires_unmark_on_dedup() -> None:
    class NoUnmark:
        async def check_and_mark(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

    with pytest.raises(TypeError):
        WebhookReceiver(ShardRouter(1), NoUnmark())  # type: ignore[arg-type]


async def test_receiver_rejects_in_prod_without_secret() -> None:
    """Собранный в проде приёмник не пропускает апдейт без секрета."""
    receiver = WebhookReceiver(ShardRouter(1), _MemoryDedup(), secret=None, require_secret=True)
    result = await receiver.handle(1, {"update_id": 1, "message": {"chat": {"id": 7}}}, None)
    assert result.status == UNAUTHORIZED


class _MemoryDedup:
    def __init__(self) -> None:
        self.seen: set[tuple[int, int]] = set()

    async def check_and_mark(
        self, bot_id: int, update_id: int, *, ttl: float, now: float | None = None
    ) -> bool:
        key = (bot_id, update_id)
        if key in self.seen:
            return False
        self.seen.add(key)
        return True

    async def unmark(self, bot_id: int, update_id: int) -> None:
        self.seen.discard((bot_id, update_id))


# --- SqlDedup: батч-коммит --------------------------------------------------


async def test_sql_dedup_batches_commits() -> None:
    conn = _FakeConn()
    dedup = SqlDedup(conn, commit_every=2)
    assert await dedup.check_and_mark(1, 1, ttl=60) is True
    assert conn.commits == 0  # первая отметка ещё в транзакции
    assert await dedup.check_and_mark(1, 2, ttl=60) is True
    assert conn.commits == 1  # вторая добила пачку


async def test_sql_dedup_unmark_and_flush_commit_immediately() -> None:
    conn = _FakeConn()
    dedup = SqlDedup(conn, commit_every=100)
    await dedup.check_and_mark(1, 1, ttl=60)
    assert conn.commits == 0
    await dedup.unmark(1, 1)
    assert conn.commits == 1

    await dedup.check_and_mark(1, 2, ttl=60)
    assert conn.commits == 1
    await dedup.flush()
    assert conn.commits == 2


async def test_sql_dedup_commit_every_one_is_default() -> None:
    conn = _FakeConn()
    dedup = SqlDedup(conn)
    await dedup.check_and_mark(1, 1, ttl=60)
    assert conn.commits == 1


# --- ShardRouter.stop -------------------------------------------------------


async def test_shard_stop_does_not_hang_on_full_queue() -> None:
    """Очередь полна, обработчик висит — остановка всё равно завершается."""
    router = ShardRouter(1, queue_size=1)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def handler(_envelope: Any) -> None:
        started.set()
        await gate.wait()

    await router.start(handler)
    assert await router.submit(_Envelope(1)) is True
    await asyncio.wait_for(started.wait(), timeout=1)
    # Второй апдейт заполняет очередь, третий получает backpressure.
    assert await router.submit(_Envelope(2)) is True
    assert await router.submit(_Envelope(3)) is False

    await asyncio.wait_for(router.stop(timeout=0.1), timeout=3)
    gate.set()


async def test_shard_stop_drains_quick_handlers() -> None:
    router = ShardRouter(2, queue_size=10)
    seen: list[int] = []

    async def handler(envelope: Any) -> None:
        seen.append(envelope.update_id)

    await router.start(handler)
    for update_id in range(5):
        assert await router.submit(_Envelope(update_id)) is True
    await asyncio.wait_for(router.stop(), timeout=3)
    assert sorted(seen) == [0, 1, 2, 3, 4]


class _Envelope:
    def __init__(self, update_id: int) -> None:
        self.update_id = update_id
        self.chat_id = 10
        self.bot_id = 1
        self.payload: dict[str, Any] = {}


# --- ActionQueue: повтор из DLQ ---------------------------------------------


async def test_requeue_dead_returns_action_to_queue() -> None:
    queue = ActionQueue(RatePolicy(), max_attempts=1)

    async def failing(_action: Action) -> None:
        raise RuntimeError("telegram недоступен")

    action = Action(key="k1", chat_id=1, kind="delete")
    assert await queue.enqueue(action) is True
    await queue.drain(failing)
    assert queue.dead_letters() and queue.dead_letters()[0] is action
    assert (await queue.stats())["dead"] == 1

    assert queue.requeue_dead() == 1
    assert queue.dead_letters() == []
    assert action.attempts == 0

    async def ok(_action: Action) -> None:
        return None

    assert await queue.drain(ok) == 1
    assert action.status == "done"


async def test_requeue_dead_by_key_and_skip_active_duplicate() -> None:
    queue = ActionQueue(RatePolicy(), max_attempts=1)

    async def failing(_action: Action) -> None:
        raise RuntimeError("нет связи")

    first = Action(key="a", chat_id=1, kind="ban")
    second = Action(key="b", chat_id=2, kind="ban")
    await queue.enqueue(first)
    await queue.enqueue(second)
    await queue.drain(failing)
    assert len(queue.dead_letters()) == 2

    # Пока «a» лежит в DLQ, появился новый живой дубль с тем же ключом.
    fresh = Action(key="a", chat_id=3, kind="ban")
    assert await queue.enqueue(fresh) is True

    assert queue.requeue_dead("a") == 0  # живой дубль не перетираем
    assert [item.key for item in queue.dead_letters()] == ["a", "b"]

    assert queue.requeue_dead("b") == 1
    assert [item.key for item in queue.dead_letters()] == ["a"]
