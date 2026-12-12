"""Тесты персистентной очереди действий: ``PgOutboxStore`` и ``ActionQueue(store=)``.

Три уровня:

* unit ``PgOutboxStore`` на фейковом соединении: какие SQL/параметры уходят в
  БД, как строки превращаются в ``Action`` (в т.ч. синтетический ключ для
  действий без ``key``);
* unit ``ActionQueue`` с фейковым стором: ``enqueue`` -> ``save``, дубль -> False,
  ``claim`` -> ``mark_done``/``reschedule``/``mark_dead``, делегирование
  ``stats``/``dead_letters``/``requeue_dead``; плюс проверка, что очередь без
  стора по-прежнему живёт в памяти;
* живой PostgreSQL (скип без ``SHIELD_PG_DSN``): дедуп по ключу, два
  параллельных ``claim`` без пересечений, ``recover_running`` после «падения»,
  DLQ и ``requeue_dead``.

Живые кейсы чистят только свои строки (``DELETE ... WHERE chat_id = ANY(...)``):
``TRUNCATE`` на этом стенде занимает минуты.
"""

from __future__ import annotations

import asyncio
import json
import time as time_module
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from app.db.pg.outbox import AUTO_KEY_PREFIX, PgOutboxStore
from app.db.pg.outbox import _to_action as row_to_action
from app.db.pg.store import open_pg_bundle
from app.services.action_queue import Action, ActionQueue, OutboxStore, RatePolicy
from tests.pg_support import PG_DSN
from tests.pg_support import available as pg_available

NOW = 1000.75
#: Уникальный префикс ключей: тесты не конфликтуют с чужими строками в общей БД.
RUN_ID = uuid.uuid4().hex[:8]


def policy(**overrides: float | int) -> RatePolicy:
    """Лимитер без ограничений: тест про очередь, а не про троттлинг."""
    params: dict[str, float | int] = {
        "per_chat_limit": 1000,
        "per_chat_window": 60.0,
        "global_limit": 1000,
        "global_window": 1.0,
    }
    params.update(overrides)
    return RatePolicy(**params)  # type: ignore[arg-type]


# ------------------------------------------------------- фейковое соединение --


class FakeConn:
    """Соединение-фейк: запоминает SQL/параметры и отдаёт заготовки по порядку.

    ``PgOutboxStore`` умеет работать с «одиночным соединением» (если у объекта
    нет ``acquire``), поэтому этого класса достаточно, чтобы проверить SQL и
    разбор строк без Postgres.
    """

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *params: Any) -> Any:
        self.calls.append((sql, params))
        return self.responses.pop(0)

    async def fetch(self, sql: str, *params: Any) -> list[Any]:
        self.calls.append((sql, params))
        return list(self.responses.pop(0))

    @property
    def sql(self) -> str:
        return self.calls[-1][0]

    @property
    def params(self) -> tuple[Any, ...]:
        return self.calls[-1][1]


def outbox_row(
    *,
    row_id: int = 7,
    chat_id: int = -100,
    kind: str = "delete",
    payload: dict[str, Any] | None = None,
    attempts: int = 0,
    next_attempt_at: int = 0,
    status: str = "pending",
    idempotency_key: str = "k-1",
) -> dict[str, Any]:
    """Строка ``action_outbox`` в том виде, в каком её ждёт ``_to_action``."""
    return {
        "id": row_id,
        "chat_id": chat_id,
        "kind": kind,
        "payload_json": json.dumps(payload or {"message_id": 5}),
        "attempts": attempts,
        "next_attempt_at": next_attempt_at,
        "status": status,
        "idempotency_key": idempotency_key,
    }


# ------------------------------------------------------- unit: PgOutboxStore --


async def test_save_dedup_and_synthetic_key() -> None:
    """``save``: конфликт по ключу -> False; без ключа — внутренний auto-ключ."""
    action = Action(key="k-1", chat_id=-100, kind="delete", payload={"message_id": 5})
    conn = FakeConn({"id": 7})
    assert await PgOutboxStore(conn).save(action, now=NOW) is True
    assert action.store_id == 7 and action.status == "pending"
    sql, params = conn.calls[-1]
    assert "ON CONFLICT (idempotency_key) DO NOTHING" in sql
    assert params[0] == -100 and params[1] == "delete"
    assert json.loads(params[2]) == {"message_id": 5}
    assert params[3] == "k-1"
    # now вниз (floor), not_before вверх (ceil): 0.0 -> 0, NOW -> 1000.
    assert params[5] == 0 and params[6] == 1000

    dup = Action(key="k-1", chat_id=-100, kind="delete")
    assert await PgOutboxStore(FakeConn(None)).save(dup, now=NOW) is False
    assert dup.store_id is None

    auto = Action(key=None, chat_id=-100, kind="delete")
    conn = FakeConn({"id": 8})
    assert await PgOutboxStore(conn).save(auto, now=NOW) is True
    assert conn.params[3].startswith(AUTO_KEY_PREFIX)
    # При чтении синтетический ключ снова становится None.
    restored = row_to_action(outbox_row(row_id=8, idempotency_key=conn.params[3]))
    assert restored.key is None and restored.store_id == 8
    # Настоящий ключ читается как есть.
    assert row_to_action(outbox_row()).key == "k-1"


async def test_claim_passes_now_and_limit() -> None:
    """``claim`` передаёт ``now`` (floor) и ``limit``, строки -> ``Action``."""
    conn = FakeConn([outbox_row(row_id=3, idempotency_key="k-3")])
    store = PgOutboxStore(conn, claim_limit=5)
    claimed = await store.claim(now=NOW, limit=2)
    assert "FOR UPDATE SKIP LOCKED" in conn.sql
    assert conn.params == (1000, 2)
    assert len(claimed) == 1
    action = claimed[0]
    assert action.store_id == 3 and action.chat_id == -100 and action.kind == "delete"
    assert action.status == "pending" and action.payload == {"message_id": 5}
    # Без ``limit`` берётся ``claim_limit`` хранилища.
    conn = FakeConn([])
    assert await PgOutboxStore(conn, claim_limit=5).claim(now=NOW) == []
    assert conn.params == (1000, 5)


async def test_mark_done_reschedule_mark_dead() -> None:
    """Итоги обработки: ``mark_done``/``reschedule``/``mark_dead`` + статусы."""
    action = Action(key="k-1", chat_id=-100, kind="delete", store_id=11, attempts=2)

    conn = FakeConn({"id": 11})
    await PgOutboxStore(conn).mark_done(action, now=NOW)
    assert "status = 'done'" in conn.sql and "last_error = NULL" in conn.sql
    assert conn.params[:2] == (11, 2) and action.status == "done"

    action.not_before = 1234.2
    conn = FakeConn({"id": 11})
    await PgOutboxStore(conn).reschedule(action, now=NOW, error="boom")
    assert "status = 'pending'" in conn.sql and "next_attempt_at = $3" in conn.sql
    # id, attempts, next_attempt_at (ceil!), updated_at (floor), error.
    assert conn.params == (11, 2, 1235, 1000, "boom")
    assert action.status == "pending"

    conn = FakeConn({"id": 11})
    await PgOutboxStore(conn).mark_dead(action, now=NOW)
    assert "status = 'dead'" in conn.sql
    assert action.status == "dead"

    # Без store_id менять нечего: ошибка, а не тихое обновление «чего-нибудь».
    with pytest.raises(ValueError, match="store_id"):
        await PgOutboxStore(FakeConn()).mark_done(Action(key="k", chat_id=1, kind="x"), now=NOW)


async def test_recover_stats_dead_letters_requeue() -> None:
    """``recover_running``/``stats``/``dead_letters``/``requeue_dead`` на фейке."""
    conn = FakeConn([{"id": 1}, {"id": 2}])
    assert await PgOutboxStore(conn).recover_running(now=NOW) == 2
    assert "status = 'running'" in conn.sql and "status = 'pending'" in conn.sql

    conn = FakeConn({"pending": 3, "running": 1, "done": 9, "dead": 4})
    stats = await PgOutboxStore(conn).stats()
    assert stats == {"pending": 3, "running": 1, "done": 9, "dead": 4, "dlq": 4}

    conn = FakeConn([outbox_row(row_id=5, status="dead")])
    dead = await PgOutboxStore(conn).dead_letters(limit=10)
    assert conn.params == (10,) and "status = 'dead'" in conn.sql
    assert dead[0].store_id == 5 and dead[0].key == "k-1"

    conn = FakeConn([{"id": 5}])
    assert await PgOutboxStore(conn).requeue_dead("k-1", now=NOW, reset_attempts=True) == 1
    assert conn.params == ("k-1", True, 1000)
    assert "status = 'dead'" in conn.sql and "status = 'pending'" in conn.sql


async def test_store_matches_outbox_protocol() -> None:
    """``PgOutboxStore`` — реализация ``OutboxStore`` (rb-checkable Protocol)."""
    assert isinstance(PgOutboxStore(FakeConn()), OutboxStore)


# ------------------------------------------------- unit: ActionQueue(store=) --


class FakeStore:
    """``OutboxStore`` в памяти: журнал вызовов + состояния по ``store_id``."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ready: list[Action] = []
        self.dead: list[Action] = []
        self.status: dict[int, str] = {}
        self.keys: dict[str, Action] = {}
        self.errors: dict[int, str | None] = {}
        self._ids = 0

    async def save(self, action: Action, *, now: float) -> bool:
        self.calls.append("save")
        if action.key is not None and action.key in self.keys:
            return False
        self._ids += 1
        action.store_id = self._ids
        action.status = "pending"
        self.status[action.store_id] = "pending"
        if action.key is not None:
            self.keys[action.key] = action
        self.ready.append(action)
        return True

    async def claim(self, *, now: float, limit: int | None = None) -> list[Action]:
        self.calls.append("claim")
        if limit is None:
            taken, self.ready = list(self.ready), []
        else:
            taken, self.ready = self.ready[:limit], self.ready[limit:]
        for action in taken:
            action.status = "running"
            self.status[action.store_id] = "running"  # type: ignore[index]
        return taken

    async def mark_done(self, action: Action, *, now: float) -> None:
        self.calls.append("mark_done")
        self.status[action.store_id] = "done"  # type: ignore[index]

    async def reschedule(self, action: Action, *, now: float, error: str | None = None) -> None:
        self.calls.append("reschedule")
        self.status[action.store_id] = "pending"  # type: ignore[index]
        self.errors[action.store_id] = error  # type: ignore[index]
        self.ready.append(action)

    async def mark_dead(self, action: Action, *, now: float) -> None:
        self.calls.append("mark_dead")
        self.status[action.store_id] = "dead"  # type: ignore[index]
        self.dead.append(action)

    async def recover_running(self, *, now: float) -> int:
        self.calls.append("recover_running")
        return 0

    async def stats(self) -> dict[str, int]:
        self.calls.append("stats")
        counts = {"pending": 0, "running": 0, "done": 0, "dead": 0}
        for state in self.status.values():
            counts[state] += 1
        counts["dlq"] = counts["dead"]
        return counts

    async def dead_letters(self) -> list[Action]:
        self.calls.append("dead_letters")
        return list(self.dead)

    async def requeue_dead(
        self, key: str | None = None, *, now: float, reset_attempts: bool = True
    ) -> int:
        self.calls.append("requeue_dead")
        returned = [item for item in self.dead if key is None or item.key == key]
        self.dead = [item for item in self.dead if item not in returned]
        for item in returned:
            item.status = "pending"
            if reset_attempts:
                item.attempts = 0
            self.status[item.store_id] = "pending"  # type: ignore[index]
            self.ready.append(item)
        return len(returned)


async def test_queue_with_store_saves_and_marks_done() -> None:
    """``enqueue`` пишет через ``save``, ``drain`` берёт ``claim`` и метит done."""
    store = FakeStore()
    queue = ActionQueue(policy(), store=store, clock=lambda: NOW)
    action = Action(key="once", chat_id=1, kind="x")

    assert await queue.enqueue(action) is True
    assert store.calls == ["save"]
    assert queue._pending == [], "в режиме стора память очереди не заполняется"

    ran: list[str] = []

    async def handler(item: Action) -> None:
        ran.append(item.kind)

    assert await queue.drain(handler, now=NOW) == 1
    assert ran == ["x"]
    assert store.calls == ["save", "claim", "mark_done"]
    assert store.status[action.store_id] == "done"  # type: ignore[index]
    assert (await queue.stats())["done"] == 1


async def test_queue_with_store_duplicate_returns_false() -> None:
    """Дубль по ключу решает стор: False и никакого второго ``Action``."""
    store = FakeStore()
    queue = ActionQueue(policy(), store=store, clock=lambda: NOW)
    assert await queue.enqueue(Action(key="same", chat_id=1, kind="x")) is True
    assert await queue.enqueue(Action(key="same", chat_id=2, kind="x")) is False
    assert await queue.enqueue(Action(key=None, chat_id=1, kind="y")) is True


async def test_queue_with_store_retry_and_dlq() -> None:
    """Провал handler'а -> ``reschedule``, исчерпание попыток -> ``mark_dead``."""
    store = FakeStore()
    queue = ActionQueue(policy(), max_attempts=2, store=store, clock=lambda: NOW)

    async def boom(item: Action) -> None:
        raise RuntimeError("tg down")

    action = Action(key="retry", chat_id=1, kind="x")
    await queue.enqueue(action)
    await queue.drain(boom, now=NOW)
    assert "reschedule" in store.calls
    assert store.status[action.store_id] == "pending"  # type: ignore[index]
    assert store.errors[action.store_id] == "RuntimeError: tg down"  # type: ignore[index]
    assert action.attempts == 1 and action.not_before == NOW + 2.0

    await queue.drain(boom, now=action.not_before)
    assert "mark_dead" in store.calls
    assert store.status[action.store_id] == "dead"  # type: ignore[index]
    assert await queue.dead_letters() == [action]
    assert await queue.requeue_dead("retry") == 1
    assert store.status[action.store_id] == "pending"  # type: ignore[index]
    assert action.attempts == 0


async def test_queue_with_store_rate_limited_keeps_attempts() -> None:
    """Не пущено лимитером: ``reschedule`` без траты попытки и с задержкой."""
    store = FakeStore()
    queue = ActionQueue(
        policy(per_chat_limit=1, per_chat_window=60.0), store=store, clock=lambda: NOW
    )
    first = Action(key="a", chat_id=1, kind="x")
    second = Action(key="b", chat_id=1, kind="x")
    await queue.enqueue(first)
    await queue.enqueue(second)

    async def handler(item: Action) -> None:
        return None

    # Лимит на чат = 1: первое пройдёт, второе останется в pending.
    assert await queue.drain(handler, now=NOW) == 1
    assert "reschedule" in store.calls
    assert second.attempts == 0
    assert second.not_before > NOW and store.status[second.store_id] == "pending"  # type: ignore[index]


async def test_queue_without_store_stays_in_memory() -> None:
    """``store=None`` — прежняя память: ни одного вызова стора, часы монотонные."""
    queue = ActionQueue(policy())
    assert queue.store is None
    assert queue.clock is time_module.monotonic

    ran: list[str] = []

    async def handler(item: Action) -> None:
        ran.append(item.kind)

    assert await queue.enqueue(Action(key="m", chat_id=1, kind="x")) is True
    assert await queue.enqueue(Action(key="m", chat_id=1, kind="x")) is False
    assert await queue.drain(handler, now=0.0) == 1
    assert ran == ["x"]
    assert queue.dead_letters() == [], "в памяти DLQ отдаётся сразу, без await"
    assert queue.requeue_dead() == 0, "в памяти счётчик возвращается сразу"


async def test_queue_with_store_uses_wall_clock_by_default() -> None:
    """С ``store`` часы по умолчанию — ``time.time``: в БД пишутся unix-секунды."""
    queue = ActionQueue(policy(), store=FakeStore())
    assert queue.clock is time_module.time
    assert queue.clock() > 1_600_000_000


# ----------------------------------------------------------- живой PostgreSQL --

needs_pg = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)
#: Схему накатываем один раз на процесс: DDL на медленном стенде — десятки секунд.
_MIGRATED = False


@pytest_asyncio.fixture
async def pg_outbox() -> AsyncIterator[PgOutboxStore]:
    """``PgOutboxStore`` на живом пуле; схема гарантированно накатана."""
    global _MIGRATED
    bundle = await open_pg_bundle(
        PG_DSN, pool_size=4, command_timeout=300, run_migrations=not _MIGRATED
    )
    _MIGRATED = True
    try:
        yield PgOutboxStore(bundle.pool, claim_limit=100)
    finally:
        await bundle.close()


async def _cleanup(store: PgOutboxStore, *chat_ids: int) -> None:
    """Удалить только свои строки: ``TRUNCATE`` на этом стенде занимает минуты."""
    async with store.pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM action_outbox WHERE chat_id = ANY($1::bigint[])", list(chat_ids)
        )


@needs_pg
async def test_pg_save_dedup_then_duplicate_false(pg_outbox: PgOutboxStore) -> None:
    """Живой PG: ``ON CONFLICT DO NOTHING`` -> повтор ключа возвращает False."""
    store = pg_outbox
    chat = -100_900_000_001
    key = f"{RUN_ID}:save"
    try:
        action = Action(key=key, chat_id=chat, kind="delete", payload={"message_id": 5})
        assert await store.save(action, now=NOW) is True
        assert isinstance(action.store_id, int) and action.store_id > 0

        dup = Action(key=key, chat_id=chat, kind="delete")
        assert await store.save(dup, now=NOW) is False
        assert dup.store_id is None

        claimed = [item for item in await store.claim(now=NOW) if item.chat_id == chat]
        assert len(claimed) == 1
        assert claimed[0].key == key and claimed[0].payload == {"message_id": 5}
        assert claimed[0].store_id == action.store_id
    finally:
        await _cleanup(store, chat)


@needs_pg
async def test_pg_two_workers_claim_disjoint(pg_outbox: PgOutboxStore) -> None:
    """Два параллельных ``claim`` делят 20 действий без пересечений."""
    store = pg_outbox
    chat = -100_900_000_002
    keys = [f"{RUN_ID}:claim:{index}" for index in range(20)]
    try:
        for key in keys:
            assert await store.save(Action(key=key, chat_id=chat, kind="delete"), now=NOW)

        second_worker = PgOutboxStore(store.pool, claim_limit=20)
        first, second = await asyncio.gather(
            store.claim(now=NOW, limit=10), second_worker.claim(now=NOW, limit=20)
        )
        mine = [item for item in first + second if item.chat_id == chat]
        assert len(mine) == 20, "каждое действие досталось ровно одному воркеру"
        assert len({item.store_id for item in mine}) == 20, "пересечений по store_id нет"
        assert sorted(item.key or "" for item in mine) == sorted(keys)

        # Всё занято (running): третий захват ничего не забирает.
        assert [item for item in await store.claim(now=NOW) if item.chat_id == chat] == []
    finally:
        await _cleanup(store, chat)


@needs_pg
async def test_pg_recover_running_after_crash(pg_outbox: PgOutboxStore) -> None:
    """После «падения» застрявшие ``running`` возвращаются в ``pending``."""
    store = pg_outbox
    chat = -100_900_000_003
    key = f"{RUN_ID}:crash"
    try:
        await store.save(Action(key=key, chat_id=chat, kind="delete"), now=NOW)
        claimed = [item for item in await store.claim(now=NOW) if item.chat_id == chat]
        assert len(claimed) == 1
        lost = claimed[0]

        # «Падение»: процесс умер, не отметив результат. Следующий старт чинит.
        assert await store.recover_running(now=NOW + 1) >= 1
        again = [item for item in await store.claim(now=NOW + 1) if item.chat_id == chat]
        assert [item.store_id for item in again] == [lost.store_id]
        assert again[0].attempts == lost.attempts, "recover не сбрасывает счётчик попыток"
        await store.mark_done(again[0], now=NOW + 2)
    finally:
        await _cleanup(store, chat)


@needs_pg
async def test_pg_dead_letter_and_requeue(pg_outbox: PgOutboxStore) -> None:
    """DLQ в БД: ``mark_dead`` -> ``dead_letters`` -> ``requeue_dead`` -> снова готово."""
    store = pg_outbox
    chat = -100_900_000_004
    key = f"{RUN_ID}:dead"
    try:
        await store.save(Action(key=key, chat_id=chat, kind="delete"), now=NOW)
        claimed = [item for item in await store.claim(now=NOW) if item.chat_id == chat]
        assert len(claimed) == 1
        action = claimed[0]
        action.attempts = 3
        await store.mark_dead(action, now=NOW)

        letters = [item for item in await store.dead_letters(limit=1000) if item.chat_id == chat]
        assert len(letters) == 1
        assert letters[0].key == key and letters[0].attempts == 3
        assert letters[0].status == "dead"

        assert await store.requeue_dead(key, now=NOW, reset_attempts=True) == 1
        requeued = [item for item in await store.claim(now=NOW + 1) if item.chat_id == chat]
        assert len(requeued) == 1 and requeued[0].attempts == 0
        await store.mark_done(requeued[0], now=NOW + 2)

        assert [item for item in await store.dead_letters(limit=1000) if item.chat_id == chat] == []
        stats = await store.stats()
        assert stats["dlq"] == stats["dead"] and stats["running"] == 0
    finally:
        await _cleanup(store, chat)


@needs_pg
async def test_pg_action_queue_end_to_end(pg_outbox: PgOutboxStore) -> None:
    """``ActionQueue(store=)`` на живом PG: save -> claim -> handler -> done."""
    store = pg_outbox
    chat = -100_900_000_005
    key = f"{RUN_ID}:queue"
    try:
        queue = ActionQueue(policy(), store=store, clock=lambda: NOW)
        assert await queue.enqueue(Action(key=key, chat_id=chat, kind="delete")) is True
        assert await queue.enqueue(Action(key=key, chat_id=chat, kind="delete")) is False

        seen: list[str] = []

        async def handler(item: Action) -> None:
            seen.append(item.key or "")

        assert await queue.drain(handler, now=NOW) >= 1
        assert seen.count(key) == 1, "ключ исполнен ровно один раз"
        # «Ровно один раз» переживает рестарт: ключ уже done в БД.
        assert await queue.enqueue(Action(key=key, chat_id=chat, kind="delete")) is False
        stats = await queue.stats()
        assert stats["pending"] == 0 and stats["done"] >= 1
    finally:
        await _cleanup(store, chat)
