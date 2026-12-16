"""One fenced Bots Long Poll step at a time; no runner or retry loop."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

import aiohttp
from yarl import URL

from .events import MAX_UPDATES, normalize_batch
from .inbox import CommitResult, DurableInbox, GapReason, PollCommit, PollCursor, PollLease

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_TS = re.compile(r"[0-9]{1,32}\Z")


class LongPollError(Exception):
    """Base for redacted errors from the Long Poll transport (not VK API errors)."""


class LongPollProtocolError(LongPollError):
    pass


class LongPollNetworkError(LongPollError):
    pass


class LongPollHttpError(LongPollError):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"Long Poll HTTP status {status}")


class LongPollApi(Protocol):
    async def call(self, method: str, params: Mapping[str, int]) -> object: ...


class PollOutcome(str, Enum):
    INITIALIZED = "initialized"
    ACCEPTED = "accepted"
    REFRESHED = "refreshed"  # failed=2; cursor unchanged
    GAP = "gap"
    BACKPRESSURE = "backpressure"
    FENCED = "fenced"


@dataclass(frozen=True, slots=True)
class _Server:
    url: URL = field(repr=False)
    key: str = field(repr=False)
    ts: str = field(repr=False)


def _ts(value: object) -> str:
    if type(value) is int and 0 <= value < 10**32:
        return str(value)
    if isinstance(value, str) and _TS.fullmatch(value):
        return value
    raise LongPollProtocolError("Invalid Long Poll timestamp")


def _server(value: object) -> _Server:
    if not isinstance(value, dict):
        raise LongPollProtocolError("Invalid Long Poll server response")
    raw_url, key = value.get("server"), value.get("key")
    if (not isinstance(raw_url, str) or not raw_url.isascii() or len(raw_url) > 2048
            or any(ord(char) <= 32 or ord(char) == 127 for char in raw_url)
            or any(char in raw_url for char in "\\?#")
            or not isinstance(key, str) or not key or len(key) > 1024
            or not key.isascii() or not key.isprintable()):
        raise LongPollProtocolError("Invalid Long Poll endpoint or key")
    try:
        url = URL(raw_url)
        if (url.scheme == "https" and url.raw_host and url.raw_user is None
                and url.raw_password is None and url.port == 443):
            return _Server(url, key, _ts(value.get("ts")))
    except ValueError:
        pass
    raise LongPollProtocolError("Invalid Long Poll endpoint")


def _invalid_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate Long Poll JSON field")
        result[key] = value
    return result


class LongPoll:
    """Use ``async with`` and call ``step`` while the caller owns/renews the lease.

    API exceptions (including their integer code and network failure type) pass
    through unchanged. a_check gets its own TLS-verified session, never the API
    bearer, proxy environment, cookie jar, or redirect policy. No network request
    or sleep is hidden in the inbox. Backpressure and gaps are observable outcomes
    for alerting and scheduling, not automatic cursor resets.
    """

    def __init__(
        self, client: LongPollApi, inbox: DurableInbox, lease: PollLease, *, wait: int = 25,
    ) -> None:
        if type(wait) is not int or not 1 <= wait <= 90:
            raise ValueError("Long Poll wait must be in 1..90 seconds")
        if type(lease.group_id) is not int or lease.group_id <= 0:
            raise ValueError("Long Poll group_id must be a positive integer")
        self._client = client
        self._inbox = inbox
        self._lease = lease
        self._wait = wait
        self._session: aiohttp.ClientSession | None = None
        self._server: _Server | None = None
        self._lock = asyncio.Lock()
        self._pending: tuple[PollCommit, PollOutcome] | None = None
        self._refresh_at: tuple[PollCursor, bool] | None = None

    async def __aenter__(self) -> LongPoll:
        if self._session is not None:
            raise RuntimeError("Long Poll session is already open")
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._wait + 10),
            trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
            headers={"Accept-Encoding": "identity"},
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        async with self._lock:
            if self._session is not None:
                await self._session.close()
                self._session = None

    async def _discover(self) -> _Server:
        return _server(await self._client.call(
            "groups.getLongPollServer", {"group_id": self._lease.group_id},
        ))

    async def _check(self, session: aiohttp.ClientSession, server: _Server, ts: str) -> dict:
        try:
            async with session.get(
                server.url, params={"act": "a_check", "key": server.key, "ts": ts,
                                    "wait": str(self._wait)}, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise LongPollHttpError(response.status)
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise LongPollProtocolError("Unsupported Long Poll content encoding")
                length = response.content_length
                if length is not None and length > MAX_RESPONSE_BYTES:
                    raise LongPollProtocolError("Long Poll response too large")
                body = bytearray()
                async for chunk in response.content.iter_chunked(65_536):
                    if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise LongPollProtocolError("Long Poll response too large")
                    body.extend(chunk)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            # aiohttp exception messages/request_info include query credentials.
            pass
        else:
            try:
                data = json.loads(body.decode("utf-8"), parse_constant=_invalid_constant,
                                  object_pairs_hook=_unique_pairs)
                if isinstance(data, dict):
                    return data
            except (ValueError, RecursionError):
                pass
            raise LongPollProtocolError("Invalid Long Poll JSON response")
        raise LongPollNetworkError("Long Poll request failed")

    async def _commit(self, change: PollCommit, success: PollOutcome) -> PollOutcome:
        # Keep at most one bounded accepted wire batch in memory until a durable
        # decision. A restart may replay it from the stored cursor instead.
        self._pending = (change, success)
        result = await self._inbox.commit(self._lease, change)
        if result is CommitResult.FULL:
            return PollOutcome.BACKPRESSURE
        self._pending = None
        if result is CommitResult.FENCED:
            return PollOutcome.FENCED
        if result is not CommitResult.COMMITTED:
            raise RuntimeError("Invalid durable inbox commit result")
        return success

    async def _refresh(self, cursor: PollCursor, *, reset: bool) -> PollOutcome:
        self._refresh_at = (cursor, reset)
        self._server = None
        server = await self._discover()
        self._server = server
        self._refresh_at = None
        if not reset:
            return PollOutcome.REFRESHED
        return await self._commit(
            PollCommit(cursor, server.ts, gap=GapReason.SERVER_RESET), PollOutcome.GAP,
        )

    async def step(self) -> PollOutcome:
        async with self._lock:
            session = self._session
            if session is None:
                raise RuntimeError("Long Poll session is not open")
            state = await self._inbox.poll_state(self._lease)
            if state is None:
                return PollOutcome.FENCED
            cursor = state.cursor
            if self._pending is not None and self._pending[0].expected != cursor:
                self._pending = None
                return PollOutcome.FENCED
            if self._refresh_at is not None and self._refresh_at[0] != cursor:
                self._refresh_at = None
                return PollOutcome.FENCED
            if not state.has_capacity:
                return PollOutcome.BACKPRESSURE
            if self._pending is not None:
                return await self._commit(*self._pending)
            if self._refresh_at is not None:
                return await self._refresh(cursor, reset=self._refresh_at[1])
            if self._server is None:
                self._server = await self._discover()
            server = self._server
            if cursor.ts is None:
                return await self._commit(PollCommit(cursor, server.ts), PollOutcome.INITIALIZED)

            ts = _ts(cursor.ts)
            data = await self._check(session, server, ts)
            if "failed" in data:
                failed = data["failed"]
                if type(failed) is not int or failed not in (1, 2, 3) or "updates" in data:
                    raise LongPollProtocolError("Invalid Long Poll failure response")
                if failed == 1:
                    return await self._commit(
                        PollCommit(cursor, _ts(data.get("ts")), gap=GapReason.HISTORY_EXPIRED),
                        PollOutcome.GAP,
                    )
                return await self._refresh(cursor, reset=failed == 3)

            next_ts = _ts(data.get("ts"))
            updates = data.get("updates")
            if not isinstance(updates, list) or len(updates) > MAX_UPDATES:
                raise LongPollProtocolError("Invalid Long Poll updates")
            deliveries = normalize_batch(
                updates, group_id=self._lease.group_id, generation=cursor.generation,
                from_ts=ts, to_ts=next_ts,
            )
            return await self._commit(PollCommit(cursor, next_ts, deliveries), PollOutcome.ACCEPTED)
