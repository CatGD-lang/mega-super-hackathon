"""Durable VK effect intents. This module never dispatches external requests."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from uuid import uuid4

from app.vk.transport.events import CHAT_BASE

from .ingress import MIN_RETENTION_SECONDS, _positive, _scope, _SQLiteStore

_PARAMS = {
    "messages.send": {"peer_id", "peer_ids", "message", "attachment", "keyboard", "forward",
                      "dont_parse_links", "disable_mentions", "reply_to"},
    "messages.edit": {"peer_id", "cmid", "message_id", "message", "attachment", "keyboard",
                      "keep_forward_messages", "keep_snippets", "dont_parse_links",
                      "disable_mentions"},
    "messages.delete": {"peer_id", "cmids", "delete_for_all"},
    "messages.sendMessageEventAnswer": {"peer_id", "event_id", "user_id", "event_data"},
    "messages.removeChatUser": {"chat_id", "member_id", "user_id"},
    "messages.pin": {"peer_id", "conversation_message_id", "cmid", "message_id"},
    "messages.unpin": {"peer_id"},
}
_MAX_PARAMS_BYTES = 64 * 1024
_RECOVERY_LIMIT = 256


class OperationStatus(str, Enum):
    QUEUED = "queued"
    CLAIMED = "claimed"  # durable reservation, network not yet permitted
    RUNNING = "running"  # dispatch may have occurred
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


class OperationConflict(ValueError):
    """The key already identifies an intent with a different wire request."""


@dataclass(frozen=True, slots=True)
class Operation:
    group_id: int
    peer_id: int
    operation_key: str = field(repr=False)
    method: str
    random_id: int | None
    status: OperationStatus
    not_before: float
    deadline: float
    attempts: int
    max_attempts: int
    finished_at: float | None = None


@dataclass(frozen=True, slots=True)
class OperationClaim:
    operation: Operation
    token: str = field(repr=False)
    expires_at: float


@dataclass(frozen=True, slots=True)
class OperationDispatch:
    claim: OperationClaim
    params_json: str = field(repr=False)

    @property
    def params(self) -> dict:
        """Fresh copy of the exact scoped request, including the allocated random_id."""
        params = json.loads(self.params_json)
        if self.claim.operation.random_id is not None:
            params["random_id"] = self.claim.operation.random_id
        return params


def operation_key(source: str, source_id: str | int, action: str, target: str | int) -> str:
    """Stable key within a group. Include the actor in source_id if not implicit there."""
    return hashlib.sha256(_json([source, source_id, action, target]).encode()).hexdigest()


def _json(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid VK operation JSON") from None


def _key(value: str) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or not value.isprintable():
        raise ValueError("Invalid VK operation key")


def _operation(row: sqlite3.Row) -> Operation:
    return Operation(row["group_id"], row["peer_id"], row["operation_key"], row["method"],
                     row["random_id"], OperationStatus(row["status"]), row["not_before"],
                     row["deadline"], row["attempts"], row["max_attempts"], row["finished_at"])


def _encode_params(method: str, peer_id: int, params: Mapping[str, object]) -> str:
    body = dict(params)
    if method not in _PARAMS or body.keys() - _PARAMS[method]:
        raise ValueError("Unsupported VK operation method or parameter")
    if method == "messages.removeChatUser":
        expected = peer_id - CHAT_BASE
        if expected <= 0 or type(body.get("chat_id")) is not int or body["chat_id"] != expected:
            raise ValueError("Invalid VK operation chat scope")
    elif method == "messages.send" and "peer_ids" in body:
        peers = body["peer_ids"]
        if ("peer_id" in body or not isinstance(peers, (tuple, list)) or len(peers) != 1
                or type(peers[0]) is not int or peers[0] != peer_id):
            raise ValueError("Invalid VK operation peer scope")
    elif type(body.get("peer_id")) is not int or body["peer_id"] != peer_id:
        raise ValueError("Invalid VK operation peer scope")
    encoded = _json(body)
    try:
        size = len(encoded.encode())
    except UnicodeError:
        raise ValueError("Invalid VK operation encoding") from None
    if size > _MAX_PARAMS_BYTES:
        raise ValueError("VK operation payload too large")
    return encoded


class SQLiteOperations(_SQLiteStore):
    """Claim → commit begin_dispatch → call VK → commit a fenced outcome.

    Never call VK unless begin_dispatch returned a dispatch. Reclaimed reservations
    have a new token. Expired running work becomes unknown and is never ready again.
    Stop/restart is safe without deleting rows or changing random_id. If interrupted
    while awaiting a write, treat its commit as uncertain and re-read durable state.
    """

    def __init__(
        self, path: str | Path, *, retention_seconds: float = MIN_RETENTION_SECONDS,
        clock: Callable[[], float] = time.time, busy_timeout_ms: int = 5000,
        on_terminal: Callable[[sqlite3.Connection, Operation], None] | None = None,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=busy_timeout_ms)
        _positive(retention_seconds)
        if retention_seconds < MIN_RETENTION_SECONDS:
            raise ValueError("VK operation retention is shorter than the replay window")
        self._retention = retention_seconds
        self._on_terminal = on_terminal

    def _notify_terminal(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        if self._on_terminal is not None:
            self._on_terminal(conn, _operation(row))

    @staticmethod
    def _find(conn: sqlite3.Connection, group_id: int, key: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM vk_operations WHERE group_id = ? AND operation_key = ?",
                            (group_id, key)).fetchone()

    @staticmethod
    def put_in_transaction(
        conn: sqlite3.Connection, now: float, group_id: int, key: str, *, peer_id: int,
        method: str, params: Mapping[str, object], deadline: float, not_before: float | None = None,
        max_attempts: int = 3,
    ) -> Operation:
        """Compose with local SQL/ingress completion under caller's BEGIN IMMEDIATE.

        Use only trusted immutable request fields, not tokens or provider replies.
        Idempotent replay returns the original schedule/attempt budget; changed wire
        intent raises OperationConflict even after the payload is dropped.
        """
        if not conn.in_transaction:
            raise ValueError("VK operation intent requires an active write transaction")
        _scope(group_id)
        _scope(peer_id, peer=True)
        _key(key)
        encoded = _encode_params(method, peer_id, params)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        existing = SQLiteOperations._find(conn, group_id, key)
        if existing is not None:
            if (existing["peer_id"], existing["method"], existing["intent_hash"]) != (
                peer_id, method, digest,
            ):
                raise OperationConflict("VK operation key already used for a different intent")
            return _operation(existing)
        if not_before is None:
            not_before = now
        if (not math.isfinite(deadline) or not math.isfinite(not_before)
                or max(now, not_before) >= deadline or type(max_attempts) is not int
                or not 1 <= max_attempts <= 100):
            raise ValueError("Invalid VK operation schedule")
        random_id = None
        if method == "messages.send":
            for _ in range(32):
                candidate = secrets.randbelow(2**32 - 1) - 2**31
                candidate += candidate >= 0  # signed int32, excluding zero
                if not conn.execute(
                    "SELECT 1 FROM vk_operations WHERE group_id = ? AND peer_id = ? "
                    "AND random_id = ?",
                    (group_id, peer_id, candidate),
                ).fetchone():
                    random_id = candidate
                    break
            else:
                raise RuntimeError("VK random_id allocation exhausted")
        row = conn.execute(
            """INSERT INTO vk_operations(group_id, operation_key, peer_id, method, intent_hash,
                                          params_json, random_id, status, created_at, not_before,
                                          deadline, max_attempts)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?) RETURNING *""",
            (group_id, key, peer_id, method, digest, encoded, random_id, now, not_before,
             deadline, max_attempts),
        ).fetchone()
        return _operation(row)

    async def put(
        self, group_id: int, key: str, *, peer_id: int, method: str, params: Mapping[str, object],
        deadline: float, not_before: float | None = None, max_attempts: int = 3,
    ) -> Operation:
        return await self._run(lambda conn, now: self.put_in_transaction(
            conn, now, group_id, key, peer_id=peer_id, method=method, params=params,
            deadline=deadline, not_before=not_before, max_attempts=max_attempts,
        ))

    async def get(self, group_id: int, key: str) -> Operation | None:
        _scope(group_id)
        _key(key)

        def work(conn: sqlite3.Connection, now: float) -> Operation | None:
            row = self._find(conn, group_id, key)
            if row is None:
                return None
            return _operation(row)

        return await self._run(work, write=False)

    def _reap(self, conn: sqlite3.Connection, now: float, group_id: int) -> int:
        # A running request can never be made ready again by timeout or restart.
        recovered = conn.execute(
            """UPDATE vk_operations SET status = CASE status WHEN 'running' THEN 'unknown'
                                                                     ELSE 'queued' END,
                   finished_at = CASE status WHEN 'running' THEN ? END,
                   claim_token = NULL, claim_expires_at = NULL
               WHERE rowid IN (SELECT rowid FROM vk_operations
                   WHERE group_id = ? AND status IN ('claimed', 'running')
                    AND claim_expires_at <= ? LIMIT ?) RETURNING *""",
            (now, group_id, now, _RECOVERY_LIMIT),
        ).fetchall()
        expired = conn.execute(
            """UPDATE vk_operations SET status = 'failed', finished_at = ?, params_json = NULL,
                   claim_token = NULL, claim_expires_at = NULL
               WHERE rowid IN (SELECT rowid FROM vk_operations
                   WHERE group_id = ? AND status IN ('queued', 'claimed')
                    AND deadline <= ? LIMIT ?) RETURNING *""",
            (now, group_id, now, _RECOVERY_LIMIT),
        ).fetchall()
        if self._on_terminal is not None:
            for row in (*recovered, *expired):
                if row["status"] != "queued":
                    self._notify_terminal(conn, row)
        return len(recovered) + len(expired)

    async def reap(self, group_id: int) -> int:
        """Recover a bounded batch of expired claims/deadlines, including after restart."""
        _scope(group_id)
        return await self._run(lambda conn, now: self._reap(conn, now, group_id))

    async def claim(
        self, group_id: int, *, ttl_seconds: float, method: str | None = None,
    ) -> OperationClaim | None:
        """Reserve only work owned by this consumer when a method is specified."""
        _scope(group_id)
        _positive(ttl_seconds)
        if method is not None and method not in _PARAMS:
            raise ValueError("Unsupported VK operation method")

        def work(conn: sqlite3.Connection, now: float) -> OperationClaim | None:
            self._reap(conn, now, group_id)
            token = uuid4().hex
            row = conn.execute(
                """UPDATE vk_operations SET status = 'claimed',
                       claim_token = ?, claim_expires_at = min(?, deadline)
                   WHERE rowid = (SELECT rowid FROM vk_operations
                        WHERE group_id = ? AND status = 'queued' AND not_before <= ?
                          AND deadline > ? AND (? IS NULL OR method = ?)
                       ORDER BY not_before, rowid LIMIT 1) RETURNING *""",
                 (token, now + ttl_seconds, group_id, now, now, method, method),
            ).fetchone()
            return OperationClaim(_operation(row), token, row["claim_expires_at"]) if row else None

        return await self._run(work)

    @staticmethod
    def _update(conn, now, claim, status, sql, params, *, extra_sql="", extra_params=()):
        op = claim.operation
        return conn.execute(
            f"""UPDATE vk_operations SET {sql} WHERE group_id = ? AND peer_id = ?
               AND operation_key = ? AND status = ? AND claim_token = ? AND claim_expires_at > ?
               {extra_sql} RETURNING *""",
            (*params, op.group_id, op.peer_id, op.operation_key, status, claim.token, now,
             *extra_params),
        ).fetchone()

    async def begin_dispatch(
        self, claim: OperationClaim, *,
        authorize: Callable[[sqlite3.Connection, float], bool] | None = None,
    ) -> OperationDispatch | None:
        """Acknowledge dispatch durably once; never pass the returned request around for replay."""
        def work(conn: sqlite3.Connection, now: float) -> OperationDispatch | None:
            if authorize is not None and not authorize(conn, now):
                self._reject(conn, now, claim)
                return None
            row = self._update(
                conn, now, claim, "claimed", "status = 'running', attempts = attempts + 1", (),
                extra_sql="AND deadline > ? AND attempts < max_attempts", extra_params=(now,),
            )
            if row is None:
                return None
            return OperationDispatch(OperationClaim(_operation(row), claim.token,
                                                    row["claim_expires_at"]), row["params_json"])

        return await self._run(work)

    def _reject(self, conn: sqlite3.Connection, now: float, claim: OperationClaim) -> bool:
        row = self._update(
            conn, now, claim, "claimed", "status = 'failed', finished_at = ?, params_json = NULL, "
            "claim_token = NULL, claim_expires_at = NULL", (now,),
        )
        if row is not None:
            self._notify_terminal(conn, row)
        return row is not None

    async def reject_claim(self, claim: OperationClaim) -> bool:
        """Record a definitive denial without ever marking the request as dispatched."""
        return await self._run(lambda conn, now: self._reject(conn, now, claim))

    async def release_claim(self, claim: OperationClaim) -> bool:
        """Return a proven unstarted operation. Does not accept a running claim."""
        return await self._run(lambda conn, now: self._update(
            conn, now, claim, "claimed",
            "status = 'queued', claim_token = NULL, claim_expires_at = NULL", (),
        ) is not None)

    @staticmethod
    def finish_in_transaction(
        conn: sqlite3.Connection, now: float, claim: OperationClaim, *, outcome: OperationStatus,
    ) -> bool:
        """Compose a verified result with local writes; no provider call in this transaction."""
        if not conn.in_transaction:
            raise ValueError("VK operation completion requires an active write transaction")
        if not isinstance(outcome, OperationStatus) or outcome not in (
            OperationStatus.SUCCEEDED, OperationStatus.FAILED, OperationStatus.UNKNOWN,
        ):
            raise ValueError("Invalid VK operation outcome")
        return SQLiteOperations._update(
            conn, now, claim, "running",
            "status = ?, finished_at = ?, "
            "params_json = CASE WHEN ? = 'unknown' THEN params_json END, "
            "claim_token = NULL, claim_expires_at = NULL", (outcome.value, now, outcome.value),
        ) is not None

    async def finish(self, claim: OperationClaim, *, outcome: OperationStatus) -> bool:
        def work(conn: sqlite3.Connection, now: float) -> bool:
            if not self.finish_in_transaction(conn, now, claim, outcome=outcome):
                return False
            if self._on_terminal is not None:
                op = claim.operation
                self._notify_terminal(conn, self._find(conn, op.group_id, op.operation_key))
            return True

        return await self._run(work)

    async def retry_not_accepted(self, claim: OperationClaim, *, delay_seconds: float) -> bool:
        """Only for a documented non-acceptance, NEVER for timeout or ambiguous mutation.

        Caller chooses backoff/jitter. Exhausted budget/deadline terminally fails.
        A later dispatch has the original request and random_id, not a new intent.
        """
        _positive(delay_seconds)

        def work(conn: sqlite3.Connection, now: float) -> bool:
            restart_at = now + delay_seconds
            retry = "attempts < max_attempts AND ? < deadline"
            row = self._update(
                conn, now, claim, "running",
                f"status = CASE WHEN {retry} THEN 'queued' ELSE 'failed' END, "
                f"not_before = CASE WHEN {retry} THEN ? ELSE not_before END, "
                f"finished_at = CASE WHEN NOT ({retry}) THEN ? END, "
                f"params_json = CASE WHEN {retry} THEN params_json END, "
                "claim_token = NULL, claim_expires_at = NULL",
                (restart_at, restart_at, restart_at, restart_at, now, restart_at),
            )
            if row is not None and row["status"] == "failed":
                self._notify_terminal(conn, row)
            return row is not None

        return await self._run(work)

    async def reconcile(self, group_id: int, key: str, *, outcome: OperationStatus) -> bool:
        """Resolve an unknown only on explicit external proof; cannot put it back in the queue."""
        _scope(group_id)
        _key(key)
        if outcome is not OperationStatus.SUCCEEDED and outcome is not OperationStatus.FAILED:
            raise ValueError("Invalid reconciled VK operation outcome")
        def work(conn: sqlite3.Connection, now: float) -> bool:
            row = conn.execute(
                """UPDATE vk_operations SET status = ?, params_json = NULL, finished_at = ?
                   WHERE group_id = ? AND operation_key = ? AND status = 'unknown' RETURNING *""",
                (outcome.value, now, group_id, key),
            ).fetchone()
            if row is not None:
                self._notify_terminal(conn, row)
            return row is not None

        return await self._run(work)

    async def prune(self, group_id: int, *, limit: int = 1000) -> int:
        """Release expired terminal dedup keys/random_ids; never delete open/unknown intents."""
        _scope(group_id)
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise ValueError("Invalid VK prune limit")
        return await self._run(lambda conn, now: conn.execute(
            """DELETE FROM vk_operations WHERE rowid IN (SELECT rowid FROM vk_operations
               WHERE group_id = ? AND status IN ('succeeded', 'failed') AND finished_at <= ?
               ORDER BY finished_at LIMIT ?)""", (group_id, now - self._retention, limit),
        ).rowcount)
