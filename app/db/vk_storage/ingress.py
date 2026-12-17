"""SQLite Long Poll port and durable, group/peer-scoped consumer queue."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

from app.vk.transport.events import (
    MAX_UPDATES,
    ButtonPress,
    ClientCapabilities,
    Delivery,
    DirectMessagePermission,
    IncomingEdit,
    IncomingMessage,
    MediaRef,
    MemberChange,
    NormalizedEvent,
    OutgoingMessage,
    Quote,
    ServiceAction,
)
from app.vk.transport.inbox import (
    CommitResult,
    GapReason,
    PollCommit,
    PollCursor,
    PollGap,
    PollLease,
    PollState,
)

MIN_RETENTION_SECONDS = 14 * 86400
_INT_MAX = 2**63 - 1
_KINDS = {kind.__name__: kind for kind in (
    IncomingMessage, IncomingEdit, OutgoingMessage, ServiceAction, MemberChange,
    ButtonPress, DirectMessagePermission,
)}
_TS = re.compile(r"[0-9]{1,32}\Z")
_T = TypeVar("_T")


def _scope(value: int, *, peer: bool = False) -> None:
    if type(value) is not int or not value or not (-_INT_MAX if peer else 1) <= value <= _INT_MAX:
        raise ValueError("Invalid VK scope")


def _positive(value: float) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("Invalid VK interval")


class _SQLiteStore:
    def __init__(self, path: str | Path, *, clock: Callable[[], float], busy_timeout_ms: int):
        if str(path) in ("", ":memory:"):
            raise ValueError("VK storage requires a shared database file")
        if type(busy_timeout_ms) is not int or not 1 <= busy_timeout_ms <= 30_000:
            raise ValueError("Invalid SQLite busy timeout")
        self._path = path
        self._clock = clock
        self._timeout = busy_timeout_ms / 1000

    async def _run(self, work: Callable[[sqlite3.Connection, float], _T], *, write=True) -> _T:
        # A connection belongs to exactly one transaction, even if the awaiter is cancelled.
        # Bounded busy waiting happens in the worker thread, never on the event loop.
        def run() -> _T:
            with closing(sqlite3.connect(self._path, timeout=self._timeout)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA synchronous = FULL")
                with conn:
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    return work(conn, self._clock())

        return await asyncio.to_thread(run)


def _cursor(row: sqlite3.Row) -> PollCursor:
    gap = None
    if row["gap_reason"] is not None:
        gap = PollGap(GapReason(row["gap_reason"]), row["gap_from_ts"], row["gap_to_ts"],
                      row["gap_revision"])
    return PollCursor(row["ts"], row["revision"], row["generation"], gap)


def _pack(group_id: int, delivery: Delivery) -> tuple[str | None, str | None]:
    if not isinstance(delivery.delivery_key, str) or not 1 <= len(delivery.delivery_key) <= 128:
        raise ValueError("Invalid VK delivery key")
    event = delivery.event
    if event is None:
        if delivery.peer_id is not None or delivery.diagnostic != "malformed_update":
            raise ValueError("Invalid VK diagnostic delivery")
        return None, None
    name = type(event).__name__
    if (_KINDS.get(name) is not type(event) or delivery.diagnostic is not None
            or event.bot_id != group_id or event.native_peer_id != delivery.peer_id
            or event.chat_id is not None):
        raise ValueError("Invalid VK delivery scope")
    _scope(delivery.peer_id, peer=True)
    return name, json.dumps(asdict(event), ensure_ascii=False, separators=(",", ":"))


def _quote(data: dict | None) -> Quote | None:
    if data is None:
        return None
    data["reply"] = _quote(data["reply"])
    data["forwards"] = tuple(_quote(item) for item in data["forwards"])
    data["media_refs"] = tuple(MediaRef(**item) for item in data["media_refs"])
    return Quote(**data)


def _unpack(kind: str, payload: str) -> NormalizedEvent:
    data = json.loads(payload)
    data["reply"] = _quote(data["reply"])
    data["forwards"] = tuple(_quote(item) for item in data["forwards"])
    data["media_refs"] = tuple(MediaRef(**item) for item in data["media_refs"])
    caps = data["capabilities"]
    caps["button_actions"] = tuple(caps["button_actions"])
    data["capabilities"] = ClientCapabilities(**caps)
    return _KINDS[kind](**data)


@dataclass(frozen=True, slots=True)
class InboxClaim:
    group_id: int
    peer_id: int
    ingest_seq: int
    received_at: float
    delivery_key: str = field(repr=False)
    token: str = field(repr=False)
    expires_at: float
    event: NormalizedEvent = field(repr=False)


class SQLiteInbox(_SQLiteStore):
    """Use a migrated WAL database. Limits are per group; run prune periodically.

    Payloads are normalized, never raw replies; terminal rows retain only dedup/diagnostic
    metadata. Pending rows survive pruning and restarts. Replay must not replay effects:
    handlers should atomically acknowledge with local changes and stage an operation intent.
    """

    def __init__(
        self, path: str | Path, *, capacity: int = 5000, retained_capacity: int = 250_000,
        max_active_peers: int = 16, retention_seconds: float = MIN_RETENTION_SECONDS,
        clock: Callable[[], float] = time.time, busy_timeout_ms: int = 5000,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=busy_timeout_ms)
        _positive(retention_seconds)
        if (type(capacity) is not int or not MAX_UPDATES <= capacity <= _INT_MAX
                or type(retained_capacity) is not int
                or not capacity <= retained_capacity <= _INT_MAX
                or type(max_active_peers) is not int or not 1 <= max_active_peers <= capacity
                or retention_seconds < MIN_RETENTION_SECONDS):
            raise ValueError("Invalid VK inbox limits")
        self._capacity = capacity
        self._retained_capacity = retained_capacity
        self._max_active_peers = max_active_peers
        self._retention = retention_seconds

    async def acquire(self, group_id: int, *, ttl_seconds: float) -> PollLease | None:
        _scope(group_id)
        _positive(ttl_seconds)

        def work(conn: sqlite3.Connection, now: float) -> PollLease | None:
            row = conn.execute(
                """INSERT INTO vk_poll_cursor(group_id, epoch, lease_expires_at) VALUES (?, 1, ?)
                   ON CONFLICT(group_id) DO UPDATE SET epoch = epoch + 1,
                       lease_expires_at = excluded.lease_expires_at, last_live_poll_at = NULL
                   WHERE lease_expires_at IS NULL OR lease_expires_at <= ?
                   RETURNING epoch""", (group_id, now + ttl_seconds, now),
            ).fetchone()
            return PollLease(group_id, row["epoch"]) if row else None

        return await self._run(work)

    async def renew(self, lease: PollLease, *, ttl_seconds: float) -> bool:
        _positive(ttl_seconds)
        return await self._set_lease_expiry(lease, ttl_seconds)

    async def release(self, lease: PollLease) -> None:
        await self._set_lease_expiry(lease, None)

    async def _set_lease_expiry(self, lease: PollLease, ttl_seconds: float | None) -> bool:
        return await self._run(lambda conn, now: bool(conn.execute(
            """UPDATE vk_poll_cursor SET lease_expires_at = ?
               WHERE group_id = ? AND epoch = ? AND lease_expires_at > ?""",
            (None if ttl_seconds is None else now + ttl_seconds, lease.group_id, lease.epoch, now),
        ).rowcount))

    @staticmethod
    def _active(conn: sqlite3.Connection, lease: PollLease, now: float) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM vk_poll_cursor WHERE group_id = ? AND epoch = ? "
            "AND lease_expires_at > ?",
            (lease.group_id, lease.epoch, now),
        ).fetchone()

    @staticmethod
    def _pending(conn: sqlite3.Connection, group_id: int) -> int:
        return conn.execute(
            "SELECT count(*) FROM vk_inbox WHERE group_id = ? AND status IN ('pending', 'claimed')",
            (group_id,),
        ).fetchone()[0]

    async def poll_state(self, lease: PollLease) -> PollState | None:
        def work(conn: sqlite3.Connection, now: float) -> PollState | None:
            row = self._active(conn, lease, now)
            if row is None:
                return None
            return PollState(_cursor(row), row["retained_count"] < self._retained_capacity
                             and self._pending(conn, lease.group_id) < self._capacity)

        return await self._run(work, write=False)

    async def commit(self, lease: PollLease, change: PollCommit) -> CommitResult:
        group_id = lease.group_id

        def work(conn: sqlite3.Connection, now: float) -> CommitResult:
            row = self._active(conn, lease, now)
            if row is None or _cursor(row) != change.expected:
                return CommitResult.FENCED
            if (not _TS.fullmatch(change.next_ts) or len(change.deliveries) > MAX_UPDATES
                    or (change.gap is not None and not isinstance(change.gap, GapReason))):
                raise ValueError("Invalid VK poll transition")
            fresh = {}
            for delivery in change.deliveries:
                key = delivery.delivery_key
                if key not in fresh and not conn.execute(
                    "SELECT 1 FROM vk_inbox WHERE group_id = ? AND delivery_key = ?",
                    (group_id, key),
                ).fetchone():
                    fresh[key] = delivery
            new_pending = sum(delivery.event is not None for delivery in fresh.values())
            if (row["retained_count"] + len(fresh) > self._retained_capacity
                    or self._pending(conn, group_id) + new_pending > self._capacity):
                return CommitResult.FULL
            seq = row["last_ingest_seq"]
            inserts = []
            for delivery in fresh.values():
                seq += 1
                kind, payload = _pack(group_id, delivery)
                inserts.append((group_id, delivery.delivery_key, seq, delivery.peer_id,
                                "dead" if kind is None else "pending", now,
                                now if kind is None else None, kind, payload, delivery.diagnostic))
            conn.executemany(
                """INSERT INTO vk_inbox(group_id, delivery_key, ingest_seq, peer_id, status,
                                        received_at, finished_at, kind, payload, diagnostic)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", inserts,
            )
            cursor = change.next_cursor()
            gap = cursor.gap
            conn.execute(
                """UPDATE vk_poll_cursor SET ts = ?, revision = ?, generation = ?, gap_reason = ?,
                   gap_from_ts = ?, gap_to_ts = ?, gap_revision = ?, last_ingest_seq = ?,
                    retained_count = retained_count + ?,
                    last_live_poll_at = CASE WHEN ? THEN ? ELSE last_live_poll_at END
                    WHERE group_id = ?""",
                (cursor.ts, cursor.revision, cursor.generation, gap.reason.value if gap else None,
                 gap.from_ts if gap else None, gap.to_ts if gap else None,
                 gap.revision if gap else None, seq, len(inserts),
                 change.expected.ts is not None and gap is None, now, group_id),
            )
            return CommitResult.COMMITTED

        return await self._run(work)

    async def claim(
        self, group_id: int, *, ttl_seconds: float, peer_id: int | None = None,
    ) -> InboxClaim | None:
        _scope(group_id)
        _positive(ttl_seconds)
        if peer_id is not None:
            _scope(peer_id, peer=True)

        def work(conn: sqlite3.Connection, now: float) -> InboxClaim | None:
            count = conn.execute(
                """SELECT count(*) FROM vk_inbox WHERE group_id = ? AND status = 'claimed'
                   AND claim_expires_at > ?""", (group_id, now),
            ).fetchone()[0]
            if count >= self._max_active_peers:
                return None
            scope_sql = " AND q.peer_id = ?" if peer_id is not None else ""
            params = (group_id, now) if peer_id is None else (group_id, now, peer_id)
            row = conn.execute(
                f"""SELECT q.* FROM vk_inbox q WHERE q.group_id = ?
                     AND q.status IN ('pending', 'claimed')
                     AND (q.status = 'pending' OR q.claim_expires_at <= ?){scope_sql}
                     AND NOT EXISTS (
                         SELECT 1 FROM vk_inbox h WHERE h.group_id = q.group_id
                         AND h.peer_id = q.peer_id AND h.status IN ('pending', 'claimed')
                         AND h.ingest_seq < q.ingest_seq
                     ) ORDER BY q.ingest_seq LIMIT 1""", params,
            ).fetchone()
            if row is None:
                return None
            token, expiry = uuid4().hex, now + ttl_seconds
            conn.execute(
                """UPDATE vk_inbox SET status = 'claimed', claim_token = ?, claim_expires_at = ?
                   WHERE group_id = ? AND delivery_key = ?""",
                (token, expiry, group_id, row["delivery_key"]),
            )
            return InboxClaim(group_id, row["peer_id"], row["ingest_seq"], row["received_at"],
                              row["delivery_key"], token, expiry,
                              _unpack(row["kind"], row["payload"]))

        return await self._run(work)

    async def renew_claim(self, claim: InboxClaim, *, ttl_seconds: float) -> bool:
        _positive(ttl_seconds)
        return await self._run(lambda conn, now: self._claim_update(
            conn, now, claim, "claim_expires_at = ?", (now + ttl_seconds,),
        ))

    async def release_claim(self, claim: InboxClaim) -> bool:
        """Return the head without acknowledging it; next claim has a different token."""
        return await self._run(lambda conn, now: self._claim_update(
            conn, now, claim, "status = 'pending', claim_token = NULL, claim_expires_at = NULL", (),
        ))

    async def owns_claim(self, claim: InboxClaim) -> bool:
        return await self._run(
            lambda conn, now: self.owns_in_transaction(conn, now, claim), write=False,
        )

    @staticmethod
    def owns_in_transaction(conn: sqlite3.Connection, now: float, claim: InboxClaim) -> bool:
        return conn.execute(
            """SELECT 1 FROM vk_inbox WHERE group_id = ? AND peer_id = ? AND delivery_key = ?
               AND status = 'claimed' AND claim_token = ? AND claim_expires_at > ?""",
            (claim.group_id, claim.peer_id, claim.delivery_key, claim.token, now),
        ).fetchone() is not None

    @staticmethod
    def _claim_update(conn, now, claim, values_sql, params) -> bool:
        return bool(conn.execute(
            f"""UPDATE vk_inbox SET {values_sql}
                WHERE group_id = ? AND peer_id = ? AND delivery_key = ?
                AND status = 'claimed' AND claim_token = ? AND claim_expires_at > ?""",
            (*params, claim.group_id, claim.peer_id, claim.delivery_key, claim.token, now),
        ).rowcount)

    @staticmethod
    def finish_in_transaction(
        conn: sqlite3.Connection, now: float, claim: InboxClaim, *, failed: bool = False,
    ) -> bool:
        """Compose with local SQL/intent under caller's BEGIN IMMEDIATE; check fence first."""
        if not conn.in_transaction:
            raise ValueError("VK inbox completion requires an active write transaction")
        return SQLiteInbox._claim_update(
            conn, now, claim,
            "status = ?, diagnostic = ?, finished_at = ?, kind = NULL, payload = NULL, "
            "claim_token = NULL, claim_expires_at = NULL",
            ("dead" if failed else "done", "processing_failed" if failed else None, now),
        )

    async def finish(self, claim: InboxClaim, *, failed: bool = False) -> bool:
        return await self._run(lambda conn, now: self.finish_in_transaction(
            conn, now, claim, failed=failed,
        ))

    async def prune(self, group_id: int, *, limit: int = 1000) -> int:
        _scope(group_id)
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise ValueError("Invalid VK prune limit")

        def work(conn: sqlite3.Connection, now: float) -> int:
            count = conn.execute(
                """DELETE FROM vk_inbox WHERE rowid IN (
                       SELECT rowid FROM vk_inbox WHERE group_id = ? AND finished_at <= ?
                       ORDER BY finished_at LIMIT ?
                   )""", (group_id, now - self._retention, limit),
            ).rowcount
            conn.execute("UPDATE vk_poll_cursor SET retained_count = retained_count - ? "
                         "WHERE group_id = ?", (count, group_id))
            return count

        return await self._run(work)
