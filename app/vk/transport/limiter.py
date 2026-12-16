"""Process-local, shared per token; use on the process's single VK event loop."""

from __future__ import annotations

import asyncio
from collections import deque
from enum import IntEnum
from hashlib import sha256
from time import monotonic


class VkPriority(IntEnum):
    ACK = 0
    SANCTION = 1
    NORMAL = 2
    BACKGROUND = 3


class VkLimiter:
    """Strict rolling one-second budgets, FIFO within each priority, no worker task."""

    def __init__(self, requests_per_second: int = 15, background_per_second: int = 5) -> None:
        if not 0 < background_per_second <= requests_per_second <= 15:
            raise ValueError("Invalid VK rate budget")
        self._limit = requests_per_second
        self._background_limit = background_per_second
        self._starts: deque[float] = deque()
        self._background: deque[float] = deque()
        self._pending: dict[VkPriority, deque[object]] = {p: deque() for p in VkPriority}
        self._changed = asyncio.Event()
        self._paused_until = 0.0
        self._method_until: dict[str, float] = {}
        self.auth_code: int | None = None

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def pause(self, seconds: float) -> None:
        """Pause all requests for this token (e.g. provider flood control)."""
        self._paused_until = max(self._paused_until, monotonic() + seconds)
        self._notify()

    def defer_method(self, method: str, seconds: float) -> None:
        """Open a method-specific cooldown without blocking unrelated calls."""
        self._method_until[method] = max(self._method_until.get(method, 0), monotonic() + seconds)

    def method_deferred(self, method: str) -> bool:
        return monotonic() < self._method_until.get(method, 0)

    async def acquire(self, priority: VkPriority = VkPriority.NORMAL) -> None:
        """Wait for a dispatch slot; cancellation removes the waiter."""
        ticket = object()
        queue = self._pending[priority]
        queue.append(ticket)
        self._notify()
        try:
            while True:
                now = monotonic()
                for starts in (self._starts, self._background):
                    while starts and now >= starts[0] + 1:
                        starts.popleft()

                ready_at = self._paused_until
                if len(self._starts) >= self._limit:
                    ready_at = max(ready_at, self._starts[0] + 1)
                background_full = len(self._background) >= self._background_limit
                if priority == VkPriority.BACKGROUND and background_full:
                    ready_at = max(ready_at, self._background[0] + 1)

                first = queue[0] is ticket and not any(
                    self._pending[p] for p in VkPriority if p < priority
                )
                if first and now >= ready_at:
                    self._starts.append(now)
                    if priority == VkPriority.BACKGROUND:
                        self._background.append(now)
                    return

                changed = self._changed
                if first:
                    try:
                        await asyncio.wait_for(changed.wait(), ready_at - now)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await changed.wait()
        finally:
            queue.remove(ticket)
            self._notify()


_LIMITERS: dict[bytes, VkLimiter] = {}


def limiter_for_token(token: str) -> VkLimiter:
    """Keep budgets/cooldowns across client recreation without storing raw keys here."""
    key = sha256(token.encode()).digest()
    limiter = _LIMITERS.get(key)
    if limiter is None:
        limiter = _LIMITERS[key] = VkLimiter()
    return limiter
