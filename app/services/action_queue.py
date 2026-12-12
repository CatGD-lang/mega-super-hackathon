"""Надёжная очередь исходящих действий к Telegram с лимитами.

Сервис модерации и обработчики не должны напрямую ждать Bot API: под
нагрузкой Telegram отвечает ``429 flood wait``, а при всплесках бот легко
превышает лимиты на чат и на весь бот. Здесь исходящие действия ставятся в
очередь, проходят через лимитер и выполняются отложенно:

- ``TokenBucket`` — пополняемое ведро с дробным остатком: идеально для
  «не больше N действий в окно».
- ``RatePolicy`` — два уровня: глобальный бакет (весь бот) и бакеты на каждый
  чат с ленивой очисткой. Возвращает ``Admission`` с ``retry_after``.
- ``ActionQueue`` — очередь с дедупликацией по ключу, ретраями с
  экспоненциальным backoff, DLQ после исчерпания попыток и гарантией
  «ровно один успешный запуск на ключ».

По умолчанию очередь целиком в памяти. Опциональный ``store``
(:class:`OutboxStore`, в проде — ``app.db.pg.outbox.PgOutboxStore``) переносит
состояния в PostgreSQL: тогда «ровно один раз по ключу» и ``pending``
переживают рестарт бота, а ``claim`` атомарно делит работу между воркерами.
Без ``store`` поведение прежнее, без единого сетевого/DB-вызова.

Время нигде не берётся из ``sleep``: все методы принимают ``now``, что делает
тесты детерминированными. Модуль не знает про Telegram — handler
инъектируется, поэтому очередь проверяется на фейках.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

Handler = Callable[["Action"], Awaitable[None]]

STATUSES = frozenset({"pending", "running", "done", "dead"})


@dataclass(slots=True)
class TokenBucket:
    """Пополняемое ведро: ``capacity`` токенов, ``refill_per_sec`` в секунду.

    Остаток хранится как float, поэтому дробное пополнение не теряется:
    при 0.5 токена/с и одном taken-токене вернуть его можно ровно через 2 с.
    """

    capacity: int
    refill_per_sec: float
    clock: Callable[[], float] = time.monotonic
    _tokens: float = field(default=0.0, init=False)
    _updated: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        if self.capacity <= 0:
            raise ValueError("capacity должен быть положительным")
        if self.refill_per_sec < 0:
            raise ValueError("refill_per_sec не может быть отрицательным")
        self._tokens = float(self.capacity)
        self._updated = None

    def _now(self, now: float | None) -> float:
        return self.clock() if now is None else now

    def _refill(self, moment: float) -> None:
        """Добавить накопленные токены (с дробным остатком) до ``capacity``."""
        if self._updated is None:
            self._updated = moment
            return
        elapsed = moment - self._updated
        if elapsed <= 0:
            # Время не идёт назад и пустой интервал ничего не пополняет.
            return
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
        self._updated = moment

    async def try_take(self, n: int = 1, *, now: float | None = None) -> bool:
        """Взять ``n`` токенов, если хватает; иначе False (ничего не берём)."""
        if n <= 0:
            raise ValueError("n должен быть положительным")
        moment = self._now(now)
        self._refill(moment)
        if self._tokens >= n:
            self._tokens -= n
            return True
        return False

    async def time_until(self, n: int = 1, *, now: float | None = None) -> float:
        """Через сколько секунд наберётся ``n`` токенов; 0 — можно сейчас."""
        if n <= 0:
            raise ValueError("n должен быть положительным")
        moment = self._now(now)
        self._refill(moment)
        if self._tokens >= n:
            return 0.0
        if self.refill_per_sec <= 0:
            return float("inf")
        return (n - self._tokens) / self.refill_per_sec


@dataclass(slots=True)
class Admission:
    """Решение лимитера: пустить действие или сказать, сколько ждать."""

    allowed: bool
    retry_after: float = 0.0
    reason: str | None = None


@dataclass(slots=True)
class RatePolicy:
    """Двухуровневый лимитер: глобально и на каждый чат.

    Аргументы задают лимит и окно в секундах. Внутри — одно глобальное ведро
    и словарь ведёр на чат; неактивные бакеты чистятся лениво, чтобы словарь
    не рос бесконечно.
    """

    per_chat_limit: int = 20
    per_chat_window: float = 60.0
    global_limit: int = 30
    global_window: float = 1.0
    clock: Callable[[], float] = time.monotonic
    _global: TokenBucket = field(init=False, repr=False)
    _chats: dict[int, TokenBucket] = field(default_factory=dict, init=False, repr=False)
    _chat_seen: dict[int, float] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.per_chat_limit <= 0 or self.per_chat_window <= 0:
            raise ValueError("лимит/окно на чат должны быть положительными")
        if self.global_limit <= 0 or self.global_window <= 0:
            raise ValueError("глобальные лимит/окно должны быть положительными")
        self._global = TokenBucket(
            capacity=self.global_limit,
            refill_per_sec=self.global_limit / self.global_window,
            clock=self.clock,
        )

    def _chat_bucket(self, chat_id: int) -> TokenBucket:
        bucket = self._chats.get(chat_id)
        if bucket is None:
            bucket = TokenBucket(
                capacity=self.per_chat_limit,
                refill_per_sec=self.per_chat_limit / self.per_chat_window,
                clock=self.clock,
            )
            self._chats[chat_id] = bucket
        return bucket

    def _purge_idle(self, moment: float) -> int:
        """Забыть чаты, простоявшие окно: их бакеты давно полны.

        Удаление полного бакета эквивалентно его повторному созданию, поэтому
        ленивая очистка не меняет поведение — только память.
        """
        removed = 0
        for chat_id, seen_at in list(self._chat_seen.items()):
            if moment - seen_at < self.per_chat_window:
                continue
            bucket = self._chats.get(chat_id)
            if bucket is not None and bucket._tokens >= bucket.capacity:
                self._chats.pop(chat_id, None)
                self._chat_seen.pop(chat_id, None)
                removed += 1
        return removed

    async def admit(self, chat_id: int, *, now: float | None = None) -> Admission:
        """Пропустить одно действие в чат ``chat_id`` или отложить.

        Сначала проверяются оба уровня без расхода токенов (``time_until``),
        затем — атомарно списывается по токену с каждого. Один поток
        asyncio, поэтому между проверкой и списанием никто не вклинится.
        """
        moment = self.clock() if now is None else now
        self._purge_idle(moment)
        self._chat_seen[chat_id] = moment
        bucket = self._chat_bucket(chat_id)

        chat_wait = await bucket.time_until(1, now=moment)
        if chat_wait > 0:
            return Admission(allowed=False, retry_after=chat_wait, reason="per_chat")
        global_wait = await self._global.time_until(1, now=moment)
        if global_wait > 0:
            return Admission(allowed=False, retry_after=global_wait, reason="global")

        await bucket.try_take(1, now=moment)
        await self._global.try_take(1, now=moment)
        return Admission(allowed=True)


@dataclass(slots=True)
class Action:
    """Исходящее действие к Telegram, ожидающее выполнения."""

    key: str | None
    chat_id: int
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    not_before: float = 0.0
    status: str = "pending"
    #: Идентификатор строки в ``action_outbox``; выставляют ``save``/``claim``.
    #: По умолчанию ``None`` — очередь в памяти о нём не знает.
    store_id: int | None = None


@runtime_checkable
class OutboxStore(Protocol):
    """Персистентная опора очереди (реализация — ``PgOutboxStore``).

    Контракт повторяет ``app.db.pg.outbox.PgOutboxStore``; все методы
    асинхронные, а время приходит явным ``now`` в unix-секундах. Очередь
    вызывает ``save`` при постановке, ``claim`` при обработке и
    ``mark_done``/``reschedule``/``mark_dead`` по результату handler'а.
    """

    async def save(self, action: Action, *, now: float) -> bool:
        """Сохранить действие; False — строка с таким ключом уже есть."""
        ...

    async def claim(self, *, now: float, limit: int | None = None) -> list[Action]:
        """Забрать готовые действия, атомарно переведя их в ``running``."""
        ...

    async def mark_done(self, action: Action, *, now: float) -> None:
        """Отметить действие выполненным."""
        ...

    async def reschedule(self, action: Action, *, now: float, error: str | None = None) -> None:
        """Вернуть действие в ``pending`` с новым ``not_before``."""
        ...

    async def mark_dead(self, action: Action, *, now: float) -> None:
        """Терминально отправить действие в DLQ."""
        ...

    async def recover_running(self, *, now: float) -> int:
        """Вернуть застрявшие ``running`` в ``pending`` (при старте бота)."""
        ...

    async def stats(self) -> dict[str, int]:
        """Счётчики очереди по статусам."""
        ...

    async def dead_letters(self) -> list[Action]:
        """Копия DLQ из хранилища."""
        ...

    async def requeue_dead(
        self, key: str | None = None, *, now: float, reset_attempts: bool = True
    ) -> int:
        """Вернуть действия из DLQ в ``pending``: все или только с ключом."""
        ...


class ActionQueue:
    """Очередь действий с лимитами, ретраями, DLQ и дедупом по ключу.

    ``key`` — опциональный идемпотентный ключ (например, sha256 от
    «chat/kind/target»). Пока действие с таким ключом в ``pending``/``running``,
    повторный ``enqueue`` вернёт False. Успешно выполненный ключ запоминается
    навсегда: «ровно один раз» важнее, чем возможность случайного повтора
    удаления/бана.

    ``store`` — опциональное персистентное хранилище (:class:`OutboxStore`).
    С ним состояния живут в БД, а не в памяти: ``enqueue`` пишет через
    ``store.save`` (дубль по ключу -> False), ``drain`` забирает готовые через
    ``store.claim`` и отмечает результат в БД. ``store=None`` — прежняя
    очередь в памяти, без сетевых вызовов.
    """

    def __init__(
        self,
        policy: RatePolicy,
        *,
        max_attempts: int = 5,
        base_backoff: float = 1.0,
        max_backoff: float = 300.0,
        clock: Callable[[], float] | None = None,
        store: OutboxStore | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts должен быть >= 1")
        if base_backoff <= 0 or max_backoff <= 0:
            raise ValueError("backoff должен быть положительным")
        self.policy = policy
        self.max_attempts = max_attempts
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff
        # В памяти — монотонные часы (защита от скачков системного времени),
        # с ``store`` — wall-clock: в БД пишутся unix-секунды.
        if clock is not None:
            self.clock = clock
        elif store is not None:
            self.clock = time.time
        else:
            self.clock = time.monotonic
        self.store = store
        # Публичный обработчик: выставляет worker_loop или тест перед drain.
        self.handler: Handler | None = None
        self._pending: list[Action] = []
        self._active: dict[str, Action] = {}
        self._done_keys: set[str] = set()
        self._dead: list[Action] = []
        self._done_count = 0
        self._last_error: dict[str, str] = {}

    # --- постановка ------------------------------------------------------

    async def enqueue(self, action: Action) -> bool:
        """Поставить действие в очередь; False — дубль по ключу.

        Дублем считается ключ, который уже ``pending``/``running`` или был
        успешно выполнен раньше. Действия без ключа не дедуплицируются.
        С ``store`` решение о дубле принимает БД (уникальный
        ``idempotency_key``), поэтому память очереди не трогаем.
        """
        if self.store is not None:
            return await self.store.save(action, now=self.clock())
        key = action.key
        if key is not None and (key in self._active or key in self._done_keys):
            return False
        if action.status != "pending":
            action.status = "pending"
        self._pending.append(action)
        if key is not None:
            self._active[key] = action
        return True

    # --- исполнение ------------------------------------------------------

    async def drain(
        self,
        handler: Handler | None = None,
        *,
        now: float | None = None,
    ) -> int:
        """Один проход: взять готовые, проверить лимит, вызвать handler.

        Возвращает число действий, которые были обработаны (успех или
        провал). Не готовые по ``not_before`` и не пропущенные лимитером
        остаются в очереди до следующего прохода. С ``store`` готовые
        забирает ``store.claim`` (атомарно), а непущенные лимитером
        возвращаются в ``pending`` с задержкой из ``Admission``.
        """
        runner = handler or self.handler
        if runner is None:
            raise RuntimeError("не задан handler для ActionQueue.drain")
        moment = self.clock() if now is None else now
        if self.store is not None:
            return await self._drain_store(runner, moment)

        handled = 0
        # Копия: список мутируется в процессе (успех/ретрай/очередь).
        for action in list(self._pending):
            if action.status != "pending" or action.not_before > moment:
                continue
            admission = await self.policy.admit(action.chat_id, now=moment)
            if not admission.allowed:
                continue
            self._drop_pending(action)
            handled += 1
            await self._run(runner, action, moment)
        return handled

    async def _drain_store(self, runner: Handler, moment: float) -> int:
        """Проход по БД: ``claim`` -> лимит -> handler -> отметка результата."""
        store = self.store
        if store is None:  # pragma: no cover - зовётся только при store!=None
            return 0
        claimed = await store.claim(now=moment)
        handled = 0
        for action in claimed:
            admission = await self.policy.admit(action.chat_id, now=moment)
            if not admission.allowed:
                # Токенов нет: попытку не тратим, просто откладываем на срок
                # из лимитера (тот же ``not_before``, что дал бы и in-memory).
                action.not_before = moment + max(0.0, admission.retry_after)
                await store.reschedule(action, now=moment)
                continue
            handled += 1
            await self._run(runner, action, moment)
        return handled

    def _drop_pending(self, target: Action) -> None:
        """Убрать ровно этот объект (идемпотентность важнее равенства полей)."""
        for index, item in enumerate(self._pending):
            if item is target:
                del self._pending[index]
                return

    async def _run(self, runner: Handler, action: Action, moment: float) -> None:
        """Выполнить действие: успех -> ``done``, ошибка -> ретрай или DLQ."""
        action.status = "running"
        try:
            await runner(action)
        except Exception as exc:  # noqa: BLE001 — любое исключение = ретрай
            await self._retry_or_die(action, exc, moment)
        else:
            action.status = "done"
            self._done_count += 1
            if action.key is not None:
                self._done_keys.add(action.key)
                self._active.pop(action.key, None)
            self._last_error.pop(action.key or "", None)
            if self.store is not None:
                await self.store.mark_done(action, now=moment)

    async def _retry_or_die(self, action: Action, exc: Exception, moment: float) -> None:
        action.attempts += 1
        self._last_error[action.key or ""] = f"{type(exc).__name__}: {exc}"
        if action.attempts >= self.max_attempts:
            action.status = "dead"
            if self.store is not None:
                await self.store.mark_dead(action, now=moment)
            else:
                self._dead.append(action)
            if action.key is not None:
                self._active.pop(action.key, None)
            logger.warning(
                "действие %s в чате %s исчерпало попытки (%d): в DLQ",
                action.kind,
                action.chat_id,
                action.attempts,
            )
            return
        delay = min(self.max_backoff, self.base_backoff * (2**action.attempts))
        action.not_before = moment + delay
        action.status = "pending"
        if self.store is not None:
            await self.store.reschedule(action, now=moment, error=f"{type(exc).__name__}: {exc}")
        else:
            self._pending.append(action)
        logger.info(
            "действие %s в чате %s повторим через %.1f c (попытка %d)",
            action.kind,
            action.chat_id,
            delay,
            action.attempts,
        )

    async def worker_loop(
        self,
        handler: Handler,
        *,
        stop: asyncio.Event,
        poll_interval: float = 0.05,
    ) -> None:
        """Крутить очередь, пока не поднят ``stop``.

        Когда готовых действий нет — не жжём CPU: ждём либо событие остановки,
        либо ``poll_interval``. Один поток: обработчик вызывается по одному.
        """
        self.handler = handler
        while not stop.is_set():
            handled = await self.drain(handler)
            if handled:
                continue
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_interval)
            except TimeoutError:
                continue

    # --- инспекция -------------------------------------------------------

    async def stats(self) -> dict[str, int]:
        """Счётчики очереди: сколько ждёт, выполнено, умерло и размер DLQ."""
        if self.store is not None:
            return await self.store.stats()
        pending = sum(1 for action in self._pending if action.status == "pending")
        return {
            "pending": pending,
            "done": self._done_count,
            "dead": len(self._dead),
            "dlq": len(self._dead),
        }

    def dead_letters(self) -> list[Action] | Awaitable[list[Action]]:
        """Копия списка «мёртвых» действий (DLQ) для ручного разбора.

        В памяти список отдаётся сразу. В режиме ``store`` DLQ живёт в БД,
        поэтому возвращается корутина: ``await queue.dead_letters()``.
        """
        if self.store is not None:
            return self.store.dead_letters()
        return list(self._dead)

    def requeue_dead(
        self, key: str | None = None, *, reset_attempts: bool = True
    ) -> int | Awaitable[int]:
        """Вернуть действия из DLQ в очередь: все или только с ключом ``key``.

        Telegram мог быть недоступен дольше, чем ``max_attempts`` с backoff, и
        действие ушло в DLQ, хотя повторить его безопасно (ключ идемпотентен).
        Возвращает число возвращённых; живой дубль с тем же ключом в очередь
        повторно не ставится. В режиме ``store`` вернётся корутина —
        ``await queue.requeue_dead(...)``.
        """
        if self.store is not None:
            return self.store.requeue_dead(key, now=self.clock(), reset_attempts=reset_attempts)
        returned = 0
        remaining: list[Action] = []
        for action in self._dead:
            if key is not None and action.key != key:
                remaining.append(action)
                continue
            if action.key is not None and action.key in self._active:
                remaining.append(action)
                continue
            if reset_attempts:
                action.attempts = 0
            action.status = "pending"
            action.not_before = 0.0
            self._pending.append(action)
            if action.key is not None:
                self._active[action.key] = action
            returned += 1
        self._dead = remaining
        return returned

    def last_error(self, key: str) -> str | None:
        """Последняя ошибка обработки действия с ключом ``key`` (если была)."""
        return self._last_error.get(key)
