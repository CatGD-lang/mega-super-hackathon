"""PostgreSQL-хранилище выделенной очереди обратного удаления.

Очередь ``sync_outbox`` отделена от ``action_outbox``: у неё есть доверенный
скоуп (``bot_id``/``org_id``/``chat_id``/``message_id`` из события), аренда с
fencing по часам PostgreSQL и журнал ``sync_action_audit``.

Ключевые правила:

* :meth:`PgSyncDeleteStore.enqueue` в одной транзакции читает событие ровно по
  ``(id, created_at, org_id)`` (одна партиция), блокирует строку ``chats``
  через ``FOR SHARE`` (изменение ``org_id``
  не проскочит между проверкой и вставкой) и только затем ставит действие.
  Аргументы ``bot_id``/``chat_id``/``message_id`` снаружи не принимаются.
* :meth:`begin_execution` выдаёт одноразовое разрешение только после проверки
  аренды и организации чата; смена владельца запрещена, пока есть hold.
* :meth:`claim` выбирает только строки своего ``bot_id``; просроченное действие
  с hold или исчерпанными попытками переводится в ``dead`` с записью в журнал.
* :meth:`complete`, :meth:`retry`, :meth:`fail`, :meth:`defer` меняют строку
  только при совпадении ``lease_id`` и неистёкшего срока; иначе возвращают
  ``None`` и ничего не пишут в журнал.
* В журнал попадают только allowlist-коды, без сырых текстов ошибок Telegram.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg

from app.db.contract.errors import Unavailable

KIND_DELETE = "delete_message"
MAX_ATTEMPTS = 5
DEFAULT_CLAIM_LIMIT = 16
DEFAULT_LEASE_TTL = 120
MAX_RETRY_AFTER = 3600

RESULT_CODES = frozenset({"deleted", "already_absent"})
ERROR_CODES = frozenset(
    {
        "network",
        "timeout",
        "flood_wait",
        "forbidden",
        "no_rights",
        "rejected",
        "chat_moved",
        "unconfirmed",
        "internal",
    }
)
AUDIT_REASONS = ERROR_CODES | {"rate_limited"}
_CONFIRMED_REJECTIONS = frozenset({"flood_wait", "forbidden", "no_rights", "rejected"})
PUBLIC_STATUS = {
    "pending": "queued",
    "running": "running",
    "done": "succeeded",
    "dead": "failed",
}

#: Часы PostgreSQL: время аренды и переходов не зависит от часов хоста.
_NOW = "(extract(epoch FROM clock_timestamp()))::bigint"

COLUMNS = (
    "id, bot_id, org_id, chat_id, message_id, event_id, event_created_at, kind, "
    "status, attempts, next_attempt_at, lease_id, lease_expires_at, "
    "last_error_code, result, created_at, updated_at, finished_at"
)

_EVENT_SQL = """
SELECT bot_id, chat_id, message_id
FROM events
WHERE id = $1 AND created_at = $2 AND org_id = $3
  AND verdict = 'review' AND action NOT ILIKE 'manual:%'
  AND NOT ('send_help' = ANY(string_to_array(action, '+')))
  AND NOT findings @> '[{"category":"SELF_HARM"}]'::jsonb
  AND NOT findings @> '[{"action_hint":"review_no_punish"}]'::jsonb
  AND NOT findings @> '[{"sensitive":true}]'::jsonb
"""
_CHAT_SQL = "SELECT org_id FROM chats WHERE chat_id = $1 FOR SHARE"
# Одной блокировки строки мало: перенос со старым снимком не увидит hold.
# Новая версия строки не даст такому переносу закоммититься.
_EXECUTION_CHAT_SQL = """
UPDATE chats SET org_id = org_id WHERE chat_id = $1 AND org_id = $2 RETURNING chat_id
"""
_EXECUTION_LEASE_SQL = f"""
SELECT org_id, chat_id FROM sync_outbox
WHERE id = $1 AND lease_id = $2::uuid AND status = 'running'
  AND lease_expires_at > {_NOW} AND execution_lease_id IS NULL
FOR UPDATE
"""
_BEGIN_EXECUTION_SQL = f"""
UPDATE sync_outbox SET execution_lease_id = lease_id, updated_at = {_NOW}
WHERE id = $1 AND lease_id = $2::uuid AND status = 'running'
  AND lease_expires_at > {_NOW} AND execution_lease_id IS NULL
RETURNING id
"""
_INSERT_SQL = f"""
INSERT INTO sync_outbox(
    bot_id, org_id, chat_id, message_id, event_id, event_created_at, kind,
    idempotency_key, status, attempts, next_attempt_at, created_at, updated_at
)
VALUES ($1, $2, $3, $4, $5, $6, '{KIND_DELETE}', $7, 'pending', 0, {_NOW}, {_NOW}, {_NOW})
ON CONFLICT (idempotency_key) DO NOTHING
RETURNING {COLUMNS}
"""
_EXISTING_SQL = f"""
SELECT {COLUMNS} FROM sync_outbox
WHERE idempotency_key = $1 AND org_id = $2
"""
_AUDIT_SQL = f"""
INSERT INTO sync_action_audit(
    action_id, org_id, actor_id, event_id, event_created_at, kind, phase,
    from_status, to_status, reason_code, attempt, request_id, created_at
)
VALUES ($1, $2, $3, $4, $5, '{KIND_DELETE}', $6, $7, $8, $9, $10, $11, {_NOW})
"""
_REAP_SQL = f"""
UPDATE sync_outbox
SET status = 'dead', lease_id = NULL, lease_expires_at = NULL,
    last_error_code = 'timeout', finished_at = {_NOW}, updated_at = {_NOW}
WHERE id IN (
    SELECT id FROM sync_outbox
    WHERE bot_id = $1 AND status = 'running'
      AND lease_expires_at <= {_NOW} AND (attempts >= $2 OR execution_lease_id IS NOT NULL)
    ORDER BY lease_expires_at, id
    LIMIT $3
    FOR UPDATE SKIP LOCKED
)
RETURNING id, org_id, event_id, event_created_at, attempts
"""
_CLAIM_SQL = f"""
UPDATE sync_outbox
SET status = 'running',
    attempts = attempts + 1,
    lease_id = gen_random_uuid(),
    lease_expires_at = {_NOW} + $3,
    updated_at = {_NOW}
WHERE id IN (
    SELECT id FROM sync_outbox
    WHERE bot_id = $1 AND execution_lease_id IS NULL
      AND (
          (status = 'pending' AND next_attempt_at <= {_NOW})
          OR (status = 'running' AND lease_expires_at <= {_NOW} AND attempts < $2)
      )
    ORDER BY next_attempt_at, id
    LIMIT $4
    FOR UPDATE SKIP LOCKED
)
RETURNING {COLUMNS}
"""
_LOCK_ACTION_SQL = "SELECT id FROM sync_outbox WHERE id = $1 FOR UPDATE"
_COMPLETE_SQL = f"""
UPDATE sync_outbox
SET status = 'done', result = $3, lease_id = NULL, lease_expires_at = NULL,
    execution_lease_id = NULL, last_error_code = NULL, finished_at = {_NOW}, updated_at = {_NOW}
WHERE id = $1 AND lease_id = $2::uuid AND status = 'running'
  AND lease_expires_at > {_NOW} AND execution_lease_id = $2::uuid
RETURNING {COLUMNS}
"""
_RETRY_DEAD = "attempts >= $3 OR (execution_lease_id IS NOT NULL AND NOT $6::boolean)"
_RETRY_SQL = f"""
UPDATE sync_outbox
SET status = CASE WHEN {_RETRY_DEAD} THEN 'dead' ELSE 'pending' END,
    next_attempt_at = CASE WHEN {_RETRY_DEAD} THEN next_attempt_at ELSE {_NOW} + $4 END,
    lease_id = NULL, lease_expires_at = NULL, last_error_code = $5,
    execution_lease_id = CASE WHEN $6 THEN NULL ELSE execution_lease_id END,
    finished_at = CASE WHEN {_RETRY_DEAD} THEN {_NOW} ELSE NULL END,
    updated_at = {_NOW}
WHERE id = $1 AND lease_id = $2::uuid AND status = 'running'
  AND lease_expires_at > {_NOW} AND (NOT $6 OR execution_lease_id = $2::uuid)
RETURNING {COLUMNS}
"""
_FAIL_SQL = f"""
UPDATE sync_outbox
SET status = 'dead', lease_id = NULL, lease_expires_at = NULL,
    execution_lease_id = CASE WHEN $4::boolean THEN NULL ELSE execution_lease_id END,
    last_error_code = $3, finished_at = {_NOW}, updated_at = {_NOW}
WHERE id = $1 AND lease_id = $2::uuid AND status = 'running'
  AND lease_expires_at > {_NOW} AND (NOT $4 OR execution_lease_id = $2::uuid)
RETURNING {COLUMNS}
"""
_DEFER_SQL = f"""
UPDATE sync_outbox
SET status = 'pending', attempts = GREATEST(attempts - 1, 0),
    next_attempt_at = {_NOW} + $3, lease_id = NULL, lease_expires_at = NULL,
    updated_at = {_NOW}
WHERE id = $1 AND lease_id = $2::uuid AND status = 'running'
  AND lease_expires_at > {_NOW} AND execution_lease_id IS NULL
RETURNING {COLUMNS}
"""
_REQUEUE_SQL = f"""
UPDATE sync_outbox
SET status = 'pending', attempts = 0, next_attempt_at = {_NOW},
    lease_id = NULL, lease_expires_at = NULL, last_error_code = NULL,
    result = NULL, finished_at = NULL, updated_at = {_NOW}
WHERE id = $1 AND org_id = $2 AND status = 'dead' AND execution_lease_id IS NULL
RETURNING {COLUMNS}
"""
_GET_SQL = f"SELECT {COLUMNS} FROM sync_outbox WHERE id = $1 AND org_id = $2"
_LIST_SQL = f"""
SELECT {COLUMNS} FROM sync_outbox
WHERE org_id = $1 AND ($2::bigint IS NULL OR id < $2)
ORDER BY id DESC
LIMIT $3
"""


class EnqueueError(Exception):
    """Отказ постановки в очередь; ``code`` безопасно отдавать клиенту."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class SyncAction:
    """Строка очереди; ``lease_id`` нужен только воркеру, не публичному API."""

    id: int
    bot_id: int
    org_id: int
    chat_id: int
    message_id: int
    event_id: int
    event_created_at: int
    kind: str
    status: str
    attempts: int
    next_attempt_at: int
    lease_id: str | None
    lease_expires_at: int | None
    last_error_code: str | None
    result: str | None
    created_at: int
    updated_at: int
    finished_at: int | None

    @property
    def public_status(self) -> str:
        """``pending→queued``, ``done→succeeded``, ``dead→failed``."""
        return PUBLIC_STATUS[self.status]


@dataclass(frozen=True, slots=True)
class EnqueueResult:
    """Результат постановки: ``created=False`` — дубль по ключу."""

    created: bool
    action: SyncAction


def _delay(seconds: float) -> int:
    return max(0, min(int(math.ceil(seconds)), MAX_RETRY_AFTER))


def _wrap(what: str, exc: BaseException) -> BaseException:
    if isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError)):
        return Unavailable(f"sync outbox: не удалось {what}: {exc}")
    return RuntimeError(f"sync outbox: не удалось {what} ({type(exc).__name__}): {exc}")


def _row(row: Any) -> SyncAction:
    lease = row["lease_id"]
    return SyncAction(
        id=int(row["id"]),
        bot_id=int(row["bot_id"]),
        org_id=int(row["org_id"]),
        chat_id=int(row["chat_id"]),
        message_id=int(row["message_id"]),
        event_id=int(row["event_id"]),
        event_created_at=int(row["event_created_at"]),
        kind=row["kind"],
        status=row["status"],
        attempts=int(row["attempts"]),
        next_attempt_at=int(row["next_attempt_at"]),
        lease_id=None if lease is None else str(lease),
        lease_expires_at=(
            None if row["lease_expires_at"] is None else int(row["lease_expires_at"])
        ),
        last_error_code=row["last_error_code"],
        result=row["result"],
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        finished_at=None if row["finished_at"] is None else int(row["finished_at"]),
    )


def _reason(code: str) -> str:
    if code not in ERROR_CODES:
        raise ValueError(f"код ошибки вне allowlist: {code!r}")
    return code


def _failure_reason(code: str, release_hold: bool) -> str:
    if release_hold and code not in _CONFIRMED_REJECTIONS:
        raise ValueError("release_hold требует подтверждённого отказа Telegram")
    return _reason(code)


class PgSyncDeleteStore:
    """Очередь обратного удаления в PostgreSQL; пул даёт оркестратор."""

    def __init__(
        self,
        pool: Any,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        claim_limit: int = DEFAULT_CLAIM_LIMIT,
        lease_ttl: int = DEFAULT_LEASE_TTL,
    ) -> None:
        self.pool = pool
        self.max_attempts = max(1, int(max_attempts))
        self.claim_limit = max(1, int(claim_limit))
        self.lease_ttl = max(1, int(lease_ttl))

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    @staticmethod
    async def _audit(
        conn: Any,
        *,
        action_id: int,
        org_id: int,
        event_id: int | None,
        event_created_at: int | None,
        phase: str,
        from_status: str | None,
        to_status: str | None,
        reason_code: str | None,
        attempt: int,
        actor_id: int | None = None,
        request_id: str | None = None,
    ) -> None:
        if reason_code is not None and reason_code not in AUDIT_REASONS:
            raise ValueError(f"код журнала вне allowlist: {reason_code!r}")
        await conn.execute(
            _AUDIT_SQL,
            action_id,
            org_id,
            actor_id,
            event_id,
            event_created_at,
            phase,
            from_status,
            to_status,
            reason_code,
            attempt,
            request_id,
        )

    async def enqueue(
        self,
        *,
        org_id: int,
        event_id: int,
        event_created_at: int,
        actor_id: int | None = None,
        request_id: str | None = None,
    ) -> EnqueueResult:
        """Поставить удаление по доверенному событию; дубль возвращает строку."""
        try:
            async with self._connection() as conn, conn.transaction():
                event = await conn.fetchrow(_EVENT_SQL, event_id, event_created_at, org_id)
                if event is None:
                    raise EnqueueError("not_found")
                if event["bot_id"] is None:
                    raise EnqueueError("bot_unresolved")
                if event["message_id"] is None:
                    raise EnqueueError("message_missing")
                chat = await conn.fetchrow(_CHAT_SQL, event["chat_id"])
                if chat is None or chat["org_id"] is None or int(chat["org_id"]) != org_id:
                    raise EnqueueError("chat_moved")

                bot_id = int(event["bot_id"])
                chat_id = int(event["chat_id"])
                message_id = int(event["message_id"])
                key = f"v1:site-delete:{org_id}:{event_created_at}:{event_id}"
                row = await conn.fetchrow(
                    _INSERT_SQL,
                    bot_id,
                    org_id,
                    chat_id,
                    message_id,
                    event_id,
                    event_created_at,
                    key,
                )
                if row is None:
                    row = await conn.fetchrow(_EXISTING_SQL, key, org_id)
                    if row is None:  # pragma: no cover - конфликт без видимой строки
                        raise RuntimeError("sync outbox: дубль ключа не найден")
                    return EnqueueResult(created=False, action=_row(row))

                action = _row(row)
                await self._audit(
                    conn,
                    action_id=action.id,
                    org_id=org_id,
                    event_id=event_id,
                    event_created_at=event_created_at,
                    phase="accepted",
                    from_status=None,
                    to_status="pending",
                    reason_code=None,
                    attempt=0,
                    actor_id=actor_id,
                    request_id=request_id,
                )
                return EnqueueResult(created=True, action=action)
        except EnqueueError:
            raise
        except Exception as exc:  # noqa: BLE001 - наружу только контекст
            raise _wrap("поставить действие", exc) from exc

    async def claim(self, *, bot_id: int, limit: int | None = None) -> list[SyncAction]:
        """Захватить готовые строки своего бота; просроченные сдаются в dead."""
        take = max(1, int(self.claim_limit if limit is None else limit))
        try:
            async with self._connection() as conn, conn.transaction():
                expired = await conn.fetch(_REAP_SQL, int(bot_id), self.max_attempts, take)
                for row in expired:
                    await self._audit(
                        conn,
                        action_id=int(row["id"]),
                        org_id=int(row["org_id"]),
                        event_id=int(row["event_id"]),
                        event_created_at=int(row["event_created_at"]),
                        phase="failed",
                        from_status="running",
                        to_status="dead",
                        reason_code="timeout",
                        attempt=int(row["attempts"]),
                    )
                rows = await conn.fetch(
                    _CLAIM_SQL, int(bot_id), self.max_attempts, self.lease_ttl, take
                )
                return [_row(row) for row in rows]
        except Exception as exc:  # noqa: BLE001
            raise _wrap("захватить действия", exc) from exc

    async def begin_execution(self, action_id: int, lease_id: str) -> bool:
        """Выдать один durable permit; Telegram можно вызвать только после True."""
        try:
            async with self._connection() as conn:
                if conn.is_in_transaction():
                    raise ValueError("begin_execution требует собственной транзакции")
                async with conn.transaction(isolation="read_committed"):
                    params = (int(action_id), lease_id)
                    target = await conn.fetchrow(_EXECUTION_LEASE_SQL, *params)
                    if target is None:
                        return False

                    chat = await conn.fetchval(
                        _EXECUTION_CHAT_SQL, target["chat_id"], target["org_id"]
                    )
                    if chat is None:
                        await self._transition_locked(
                            conn,
                            _FAIL_SQL,
                            (*params, "chat_moved", False),
                            phase="failed",
                            reason_code="chat_moved",
                        )
                        return False

                    # Ожидание блокировки чата могло занять остаток срока аренды.
                    await conn.execute("SET LOCAL synchronous_commit = on")
                    return await conn.fetchval(_BEGIN_EXECUTION_SQL, *params) is not None
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _wrap("начать выполнение", exc) from exc

    async def _transition_locked(
        self,
        conn: Any,
        sql: str,
        params: tuple[Any, ...],
        *,
        phase: str,
        reason_code: str | None,
        phase_when_dead: str | None = None,
    ) -> SyncAction | None:
        row = await conn.fetchrow(sql, *params)
        if row is None:
            return None
        action = _row(row)
        actual = (phase_when_dead or phase) if action.status == "dead" else phase
        await self._audit(
            conn,
            action_id=action.id,
            org_id=action.org_id,
            event_id=action.event_id,
            event_created_at=action.event_created_at,
            phase=actual,
            from_status="running",
            to_status=action.status,
            reason_code=reason_code,
            attempt=action.attempts,
        )
        return action

    async def _transition(
        self,
        sql: str,
        params: tuple[Any, ...],
        *,
        phase: str,
        reason_code: str | None,
        what: str,
        phase_when_dead: str | None = None,
    ) -> SyncAction | None:
        try:
            async with self._connection() as conn, conn.transaction():
                # Проверяем часы отдельным запросом после ожидания блокировки.
                if await conn.fetchval(_LOCK_ACTION_SQL, params[0]) is None:
                    return None
                return await self._transition_locked(
                    conn,
                    sql,
                    params,
                    phase=phase,
                    reason_code=reason_code,
                    phase_when_dead=phase_when_dead,
                )
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _wrap(what, exc) from exc

    async def complete(self, action_id: int, lease_id: str, result: str) -> SyncAction | None:
        """``deleted``/``already_absent`` -> ``done`` и снять hold своего lease."""
        if result not in RESULT_CODES:
            raise ValueError(f"недопустимый результат удаления: {result!r}")
        return await self._transition(
            _COMPLETE_SQL,
            (int(action_id), lease_id, result),
            phase="succeeded",
            reason_code=None,
            what="завершить действие",
        )

    async def retry(
        self,
        action_id: int,
        lease_id: str,
        reason_code: str,
        retry_after: float,
        *,
        release_hold: bool = False,
    ) -> SyncAction | None:
        """Backoff; после начала исполнения без явного отказа — ``dead`` с hold."""
        code = _failure_reason(reason_code, release_hold)
        return await self._transition(
            _RETRY_SQL,
            (int(action_id), lease_id, self.max_attempts, _delay(retry_after), code, release_hold),
            phase="deferred",
            reason_code=code,
            what="отложить действие",
            phase_when_dead="failed",
        )

    async def fail(
        self, action_id: int, lease_id: str, reason_code: str, *, release_hold: bool = False
    ) -> SyncAction | None:
        """Терминальный ``dead``; снимать hold только при явном отказе Telegram."""
        code = _failure_reason(reason_code, release_hold)
        return await self._transition(
            _FAIL_SQL,
            (int(action_id), lease_id, code, release_hold),
            phase="failed",
            reason_code=code,
            what="провалить действие",
        )

    async def defer(self, action_id: int, lease_id: str, retry_after: float) -> SyncAction | None:
        """Лимитер не пустил: вернуть в ``pending`` без траты попытки."""
        return await self._transition(
            _DEFER_SQL,
            (int(action_id), lease_id, _delay(retry_after)),
            phase="deferred",
            reason_code="rate_limited",
            what="отложить действие лимитером",
        )

    async def requeue_failed(
        self,
        org_id: int,
        action_id: int,
        *,
        actor_id: int | None = None,
        request_id: str | None = None,
    ) -> SyncAction | None:
        """Явно вернуть ``dead`` без hold; право проверяет вызывающий код."""
        try:
            async with self._connection() as conn, conn.transaction():
                row = await conn.fetchrow(_REQUEUE_SQL, int(action_id), int(org_id))
                if row is None:
                    return None
                action = _row(row)
                await self._audit(
                    conn,
                    action_id=action.id,
                    org_id=org_id,
                    event_id=action.event_id,
                    event_created_at=action.event_created_at,
                    phase="requeued",
                    from_status="dead",
                    to_status="pending",
                    reason_code=None,
                    attempt=0,
                    actor_id=actor_id,
                    request_id=request_id,
                )
                return action
        except Exception as exc:  # noqa: BLE001
            raise _wrap("вернуть действие из DLQ", exc) from exc

    async def get(self, org_id: int, action_id: int) -> SyncAction | None:
        """Прочитать действие только в своём org-скоупе."""
        try:
            async with self._connection() as conn:
                row = await conn.fetchrow(_GET_SQL, int(action_id), int(org_id))
                return None if row is None else _row(row)
        except Exception as exc:  # noqa: BLE001
            raise _wrap("прочитать действие", exc) from exc

    async def list_for_org(
        self, org_id: int, *, cursor: int | None = None, limit: int = 50
    ) -> list[SyncAction]:
        """Страница действий организации (свежие первыми)."""
        try:
            async with self._connection() as conn:
                rows = await conn.fetch(_LIST_SQL, int(org_id), cursor, max(1, int(limit)))
                return [_row(row) for row in rows]
        except Exception as exc:  # noqa: BLE001
            raise _wrap("прочитать очередь организации", exc) from exc


__all__ = [
    "AUDIT_REASONS",
    "COLUMNS",
    "DEFAULT_CLAIM_LIMIT",
    "DEFAULT_LEASE_TTL",
    "ERROR_CODES",
    "EnqueueError",
    "EnqueueResult",
    "KIND_DELETE",
    "MAX_ATTEMPTS",
    "MAX_RETRY_AFTER",
    "PgSyncDeleteStore",
    "RESULT_CODES",
    "SyncAction",
]
