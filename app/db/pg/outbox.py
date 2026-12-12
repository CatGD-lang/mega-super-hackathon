"""PostgreSQL-хранилище очереди исходящих действий (``action_outbox``).

Модуль — персистентная опора ``app.services.action_queue.ActionQueue``: пока
живая очередь держит ``pending``/``running`` в памяти, после рестарта бота
поставленные, но не выполненные действия пропадают, а «ровно один раз» по
ключу не переживает падение процесса. Здесь эти состояния лежат в таблице
``action_outbox`` (источник истины — ``db/pg/schema.sql``).

Колонки схемы <-> dataclass :class:`~app.services.action_queue.Action`:

* ``idempotency_key`` <- ``Action.key`` (уникальный); у действий без ключа
  генерируется внутренний ключ с префиксом :data:`AUTO_KEY_PREFIX`, потому что
  колонка объявлена ``NOT NULL UNIQUE`` (NULL не вставить и не сравнить как
  дубль) — при чтении такой ключ снова становится ``None``;
* ``payload`` JSONB <- ``Action.payload``: передаётся строкой ``json.dumps``
  и читается как ``payload::text`` (автоконверт ``dict`` не используется);
* ``next_attempt_at`` BIGINT <- ``Action.not_before`` (unix-секунды; дробные
  доли округляются вверх, чтобы backoff не сработал раньше срока);
* ``attempts``/``status``/``last_error`` — как у ``Action``;
* ``id`` строки возвращается в ``Action.store_id``: по нему обновляются
  ``mark_done``/``reschedule``/``mark_dead``.

Время нигде не берётся из ``now()``: все методы принимают ``now`` (unix-секунды),
поэтому тесты детерминированы, а ``ActionQueue`` должен работать с часами
``time.time`` (не ``time.monotonic``).

Владение пулом: адаптер не создаёт и не закрывает пул — его даёт оркестратор
(``app/db/pg/pool.py::open_pool``). Допускается передать и одиночное
соединение: это удобно в тестах и одноразовых скриптах.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.db.contract.errors import Unavailable
from app.services.action_queue import Action

log = logging.getLogger(__name__)

#: Колонки, которые читает любой ``RETURNING``/``SELECT`` этого модуля.
#: ``payload`` отдаётся текстом (как в ``moderation.py``) — иначе драйвер
#: вернул бы объект, а ``json.loads`` ждёт строку.
COLUMNS = (
    "id, chat_id, kind, payload::text AS payload_json, attempts, "
    "next_attempt_at, status, idempotency_key"
)
#: Префикс ключа, который адаптер подставляет действиям без ``Action.key``.
#: Управляющий символ в начале гарантирует, что с настоящим ключом
#: (sha256/hex) он не совпадёт.
AUTO_KEY_PREFIX = "\x1fauto:"
#: Сколько готовых действий забирать одним ``claim`` по умолчанию.
DEFAULT_CLAIM_LIMIT = 16

_INSERT_SQL = """
INSERT INTO action_outbox(
    chat_id, kind, payload, idempotency_key, status, attempts,
    next_attempt_at, created_at, updated_at
)
VALUES ($1, $2, $3::jsonb, $4, 'pending', $5, $6, $7, $7)
ON CONFLICT (idempotency_key) DO NOTHING
RETURNING id
"""

#: Атомарный захват готовых: подзапрос блокирует строки ``FOR UPDATE SKIP LOCKED``,
#: поэтому второй воркер пропустит уже занятые и возьмёт следующие.
CLAIM_SQL = f"""
UPDATE action_outbox
SET status = 'running', updated_at = $1
WHERE id IN (
    SELECT id FROM action_outbox
    WHERE status = 'pending' AND next_attempt_at <= $1
    ORDER BY next_attempt_at, id
    LIMIT $2
    FOR UPDATE SKIP LOCKED
)
RETURNING {COLUMNS}
"""

RECOVER_SQL = """
UPDATE action_outbox
SET status = 'pending', updated_at = $1
WHERE status = 'running'
RETURNING id
"""

MARK_DONE_SQL = """
UPDATE action_outbox
SET status = 'done', attempts = $2, updated_at = $3, last_error = NULL
WHERE id = $1
RETURNING id
"""

RESCHEDULE_SQL = """
UPDATE action_outbox
SET status = 'pending', attempts = $2, next_attempt_at = $3, updated_at = $4,
    last_error = COALESCE($5, last_error)
WHERE id = $1
RETURNING id
"""

MARK_DEAD_SQL = """
UPDATE action_outbox
SET status = 'dead', attempts = $2, updated_at = $3,
    last_error = COALESCE($4, last_error)
WHERE id = $1
RETURNING id
"""

STATS_SQL = """
SELECT
    count(*) FILTER (WHERE status = 'pending') AS pending,
    count(*) FILTER (WHERE status = 'running') AS running,
    count(*) FILTER (WHERE status = 'done')    AS done,
    count(*) FILTER (WHERE status = 'dead')    AS dead
FROM action_outbox
"""

DEAD_SQL = f"""
SELECT {COLUMNS}
FROM action_outbox
WHERE status = 'dead'
ORDER BY id
LIMIT $1
"""

REQUEUE_DEAD_SQL = """
UPDATE action_outbox
SET status = 'pending',
    attempts = CASE WHEN $2 THEN 0 ELSE attempts END,
    next_attempt_at = $3,
    updated_at = $3
WHERE status = 'dead' AND ($1::text IS NULL OR idempotency_key = $1)
RETURNING id
"""


def _unix(now: float) -> int:
    """Момент сравнения в BIGINT: вниз, чтобы «сейчас» не опережало срок."""
    return int(math.floor(now))


def _due(not_before: float) -> int:
    """``not_before`` в BIGINT: вверх, чтобы backoff не сработал раньше срока."""
    return int(math.ceil(not_before))


def _wrap(what: str, exc: BaseException) -> BaseException:
    """Ошибка драйвера -> ``Unavailable`` (сеть/пул) или ``RuntimeError``.

    Ничего не глотаем: вызывающий код должен увидеть, что действие не
    сохранилось/не отметилось, и решить, повторять ли операцию.
    """
    if isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError)):
        return Unavailable(f"outbox: не удалось {what}: {exc}")
    return RuntimeError(f"outbox: не удалось {what} ({type(exc).__name__}): {exc}")


def _db_key(action: Action) -> str:
    """Ключ для колонки ``idempotency_key``: ключ действия или синтетический."""
    if action.key is not None:
        return action.key
    return f"{AUTO_KEY_PREFIX}{uuid.uuid4().hex}"


def _to_action(row: Any) -> Action:
    """Строка ``action_outbox`` -> :class:`Action` (JSONB декодируется из текста)."""
    key = row["idempotency_key"]
    payload = json.loads(row["payload_json"] or "{}")
    return Action(
        key=None if key.startswith(AUTO_KEY_PREFIX) else key,
        chat_id=int(row["chat_id"]),
        kind=row["kind"],
        payload=payload,
        attempts=int(row["attempts"]),
        not_before=float(row["next_attempt_at"]),
        status=row["status"],
        store_id=int(row["id"]),
    )


class PgOutboxStore:
    """``action_outbox`` в PostgreSQL: сохранение, захват, ретраи и DLQ.

    Интерфейс совпадает с ``app.services.action_queue.OutboxStore``:
    ``ActionQueue(policy, store=PgOutboxStore(pool))``. Пока ``store=None``,
    очередь работает как раньше — целиком в памяти.

    Гарантии:

    * ``save`` не создаёт дубль по ключу (``ON CONFLICT DO NOTHING``), поэтому
      ``ActionQueue.enqueue`` возвращает False на повторе;
    * ``claim`` атомарен (``FOR UPDATE SKIP LOCKED``): два воркера не возьмут
      одно действие;
    * ``recover_running`` возвращает в ``pending`` строки, оставшиеся
      ``running`` после падения процесса (``attempts`` не сбрасываются).

    Про «ровно один раз»: ``mark_done`` вызывается после успешного handler,
    поэтому падение между вызовом Bot API и отметкой даёт повтор при
    восстановлении (at-least-once). Полностью «ровно один раз» через границу
    процесса недостижимо; ключ идемпотентности делает повтор безопасным.
    """

    def __init__(self, pool: Any, *, claim_limit: int = DEFAULT_CLAIM_LIMIT) -> None:
        self.pool = pool
        self.claim_limit = max(1, int(claim_limit))

    # ----------------------------------------------------------- plumbing --

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """Соединение из пула (``pool.acquire``) либо само переданное соединение."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    async def _fetchrow(self, what: str, sql: str, *params: Any) -> Any:
        try:
            async with self._connection() as conn:
                return await conn.fetchrow(sql, *params)
        except Exception as exc:  # noqa: BLE001 - наружу отдаём только контекст
            raise _wrap(what, exc) from exc

    async def _fetch(self, what: str, sql: str, *params: Any) -> list[Any]:
        try:
            async with self._connection() as conn:
                return list(await conn.fetch(sql, *params))
        except Exception as exc:  # noqa: BLE001 - наружу отдаём только контекст
            raise _wrap(what, exc) from exc

    # ---------------------------------------------------------- постановка --

    async def save(self, action: Action, *, now: float) -> bool:
        """Записать действие в очередь; False — строка с таким ключом уже есть."""
        timestamp = _unix(now)
        row = await self._fetchrow(
            "сохранить действие в outbox",
            _INSERT_SQL,
            action.chat_id,
            action.kind,
            json.dumps(action.payload, ensure_ascii=False),
            _db_key(action),
            max(0, int(action.attempts)),
            _due(action.not_before),
            timestamp,
        )
        if row is None:
            log.debug(
                "outbox: действие %s в чате %s уже есть (ключ %r)",
                action.kind,
                action.chat_id,
                action.key,
            )
            return False
        action.store_id = int(row["id"])
        action.status = "pending"
        return True

    async def claim(self, *, now: float, limit: int | None = None) -> list[Action]:
        """Забрать готовые действия в ``running`` (атомарно, без пересечений)."""
        rows = await self._fetch(
            "захватить готовые действия",
            CLAIM_SQL,
            _unix(now),
            max(1, int(self.claim_limit if limit is None else limit)),
        )
        return [_to_action(row) for row in rows]

    # ------------------------------------------------------------ результат --

    async def mark_done(self, action: Action, *, now: float) -> None:
        """Отметить действие выполненным (``status='done'``), ошибку стереть."""
        row = await self._fetchrow(
            "отметить действие выполненным",
            MARK_DONE_SQL,
            self._require_id(action),
            max(0, int(action.attempts)),
            _unix(now),
        )
        self._warn_missing(row, action, "mark_done")
        action.status = "done"

    async def reschedule(self, action: Action, *, now: float, error: str | None = None) -> None:
        """Вернуть действие в ``pending`` с новым ``next_attempt_at``.

        ``attempts`` и ``not_before`` берутся из самого ``Action``: очередь уже
        посчитала backoff. ``error=None`` не стирает прежнюю ошибку — так
        отложенная лимитером попытка не затирает текст прошлого провала.
        """
        row = await self._fetchrow(
            "перенести повтор действия",
            RESCHEDULE_SQL,
            self._require_id(action),
            max(0, int(action.attempts)),
            _due(action.not_before),
            _unix(now),
            error,
        )
        self._warn_missing(row, action, "reschedule")
        action.status = "pending"

    async def mark_dead(self, action: Action, *, now: float) -> None:
        """Терминально отправить действие в DLQ (``status='dead'``)."""
        row = await self._fetchrow(
            "отправить действие в DLQ",
            MARK_DEAD_SQL,
            self._require_id(action),
            max(0, int(action.attempts)),
            _unix(now),
            None,
        )
        self._warn_missing(row, action, "mark_dead")
        action.status = "dead"

    # --------------------------------------------------------- восстановление --

    async def recover_running(self, *, now: float) -> int:
        """Вернуть застрявшие ``running`` в ``pending`` (один раз при старте).

        ``attempts`` не сбрасываются: падение процесса не должно давать
        бесконечный цикл повторов. Возвращает число восстановленных строк.
        """
        rows = await self._fetch("восстановить застрявшие running", RECOVER_SQL, _unix(now))
        if rows:
            log.warning("outbox: восстановлено %d действий из running", len(rows))
        return len(rows)

    # ------------------------------------------------------------- инспекция --

    async def stats(self) -> dict[str, int]:
        """Счётчики очереди одним запросом (``FILTER`` по статусам)."""
        row = await self._fetchrow("прочитать счётчики очереди", STATS_SQL)
        if row is None:  # pragma: no cover - агрегат всегда возвращает строку
            return {"pending": 0, "running": 0, "done": 0, "dead": 0, "dlq": 0}
        dead = int(row["dead"])
        return {
            "pending": int(row["pending"]),
            "running": int(row["running"]),
            "done": int(row["done"]),
            "dead": dead,
            # ``dlq`` — как в ``ActionQueue.stats``: одно и то же число.
            "dlq": dead,
        }

    async def dead_letters(self, *, limit: int = 100) -> list[Action]:
        """Копия DLQ из БД (для ручного разбора), свежие — последними."""
        rows = await self._fetch("прочитать DLQ", DEAD_SQL, max(1, int(limit)))
        return [_to_action(row) for row in rows]

    async def requeue_dead(
        self, key: str | None = None, *, now: float, reset_attempts: bool = True
    ) -> int:
        """Вернуть действия из DLQ в ``pending``: все или только с ключом ``key``.

        ``key=None`` — вернуть весь DLQ (как ``ActionQueue.requeue_dead``).
        ``reset_attempts`` обнуляет счётчик попыток, чтобы действие снова
        получило полный запас ретраев. ``now`` — unix-секунды: с этого момента
        действие снова готово к захвату.
        """
        rows = await self._fetch(
            "вернуть действия из DLQ",
            REQUEUE_DEAD_SQL,
            key,
            bool(reset_attempts),
            _unix(now),
        )
        return len(rows)

    # ---------------------------------------------------------------- утилиты --

    @staticmethod
    def _require_id(action: Action) -> int:
        """``store_id`` обязателен: без него непонятно, какую строку менять."""
        if action.store_id is None:
            raise ValueError(
                "у действия нет store_id: его выдаёт только save/claim этого хранилища"
            )
        return int(action.store_id)

    @staticmethod
    def _warn_missing(row: Any, action: Action, method: str) -> None:
        """Строка не обновилась — действие удалили из таблицы мимо очереди."""
        if row is None:
            log.warning(
                "outbox: %s не нашёл строку id=%s (действие %s в чате %s)",
                method,
                action.store_id,
                action.kind,
                action.chat_id,
            )


__all__ = ["AUTO_KEY_PREFIX", "COLUMNS", "DEFAULT_CLAIM_LIMIT", "PgOutboxStore"]
