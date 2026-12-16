"""Durable, group-scoped transport port. SQLite implementation belongs to stage 2."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from .events import Delivery


@dataclass(frozen=True, slots=True)
class PollLease:
    group_id: int
    epoch: int


class GapReason(str, Enum):
    HISTORY_EXPIRED = "history_expired"  # failed=1
    SERVER_RESET = "server_reset"  # failed=3


@dataclass(frozen=True, slots=True)
class PollGap:
    reason: GapReason
    from_ts: str | None = field(repr=False)
    to_ts: str = field(repr=False)
    revision: int


@dataclass(frozen=True, slots=True)
class PollCursor:
    ts: str | None = field(default=None, repr=False)
    revision: int = 0  # CAS within a lease, even when VK returns the same ts
    generation: int = 0  # provider stream identity for positional dedup
    gap: PollGap | None = None  # latest observation; a healthy poll does not clear it


@dataclass(frozen=True, slots=True)
class PollState:
    cursor: PollCursor
    has_capacity: bool


@dataclass(frozen=True, slots=True)
class PollCommit:
    expected: PollCursor
    next_ts: str = field(repr=False)
    deliveries: tuple[Delivery, ...] = ()  # in wire order, after intentional ignores
    gap: GapReason | None = None

    def next_cursor(self) -> PollCursor:
        """Apply this transition only after the transaction's fencing/capacity checks."""
        revision = self.expected.revision + 1
        return PollCursor(
            ts=self.next_ts, revision=revision,
            generation=self.expected.generation + (self.gap is GapReason.SERVER_RESET),
            gap=self.expected.gap if self.gap is None else PollGap(
                self.gap, self.expected.ts, self.next_ts, revision,
            ),
        )


class CommitResult(str, Enum):
    COMMITTED = "committed"
    FULL = "full"
    FENCED = "fenced"  # stale/expired lease or cursor CAS mismatch


class DurableInbox(Protocol):
    """All accesses are scoped by lease.group_id; no network under a write lock.

    Acquire only an unowned/expired lease, using a fresh monotonically increasing
    epoch even after release. Renew/release only the matching active epoch, using
    store time for expiry. Shutdown is owned by the caller (stop polling, then release).

    ``commit`` verifies the active epoch/expiry AND expected cursor revision inside
    the write transaction. Dedup by (group_id, delivery_key), including completed
    rows retained across restart. Check pending capacity for all *new* rows before
    writing. FULL/FENCED or rollback changes neither inbox nor cursor nor gap.
    Allocate per-group ingest_seq for new deliveries in tuple order and record
    received_at. A future consumer claims FIFO per (group_id, peer_id) with at most
    one active claim there and fences completion; malformed deliveries are terminal
    diagnostic rows, never routed. Capacity must allow a maximum-sized valid batch
    once the queue drains. Bound retention without evicting pending rows;
    retain dedup keys across the replay window (pilot: at least 14 days).

    COMMITTED means the whole transaction is durable: insert deliveries, replace
    ts, increment revision, preserve the current gap unless a new one is supplied,
    and increment generation on SERVER_RESET only. Do not store raw VK replies or
    Long Poll credentials. A gap signals bounded reconciliation, not retro-moderation.
    """

    async def acquire(self, group_id: int, *, ttl_seconds: float) -> PollLease | None: ...

    async def renew(self, lease: PollLease, *, ttl_seconds: float) -> bool: ...

    async def release(self, lease: PollLease) -> None: ...

    async def poll_state(self, lease: PollLease) -> PollState | None:
        """None if fenced. has_capacity is only a preflight; commit rechecks."""
        ...

    async def commit(self, lease: PollLease, change: PollCommit) -> CommitResult: ...
