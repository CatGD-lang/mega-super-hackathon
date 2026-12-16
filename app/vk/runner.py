"""Own the VK process, Long Poll lease, and bounded SQLite workers."""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import aiohttp
import aiosqlite

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox
from app.db.vk_storage.operations import OperationStatus, SQLiteOperations
from app.db.vk_storage.scoped import ChatRef, PeerKind, ScopedStore
from app.services.feed_delivery import FeedPublisher
from app.utils.settings import ConfigError
from app.vk.config import VKConfig
from app.vk.domain.delivery import Client, ReplyQueue, neutral_ack
from app.vk.domain.feed import FeedCapture
from app.vk.transport.capabilities import probe_readiness
from app.vk.transport.client import VkClient
from app.vk.transport.errors import VkAuthError, VkError, VkFatalError, VkTransientError
from app.vk.transport.events import CHAT_BASE, ButtonPress, IncomingMessage
from app.vk.transport.inbox import PollLease
from app.vk.transport.long_poll import LongPoll, LongPollError, PollOutcome

logger = logging.getLogger(__name__)
_POLL_LEASE = 45
_RENEW_INTERVAL = 10
_CLAIM_TTL = 45
_HANDLER_TIMEOUT = 15
_SHUTDOWN_GRACE = 8
_IDLE_INTERVAL = 0.25
_SCHEMA = frozenset({"027_vk_scope", "028_vk_ingress"})


@dataclass(frozen=True, slots=True)
class RuntimePolicy:
    peers: frozenset[int] = frozenset()
    direct_messages: bool = False
    commands: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RuntimePolicy:
        raw = env.get("SHIELD_VK_CONVERSATION_PEERS", "").strip()
        parts = [part.strip() for part in raw.split(",")] if raw else []
        if len(parts) > 256 or any(
            not value.isascii() or not value.isdecimal() or len(value) > 16
            or not CHAT_BASE < int(value) < 2**52 for value in parts
        ):
            raise ConfigError("SHIELD_VK_CONVERSATION_PEERS: ожидаются VK peer ID бесед")

        def flag(key: str) -> bool:
            value = env.get(key, "false").strip().lower()
            if value not in {"true", "false"}:
                raise ConfigError(f"{key}: ожидается true/false")
            return value == "true"

        return cls(frozenset(map(int, parts)), flag("SHIELD_VK_DIRECT_MESSAGES"),
                   flag("SHIELD_VK_COMMANDS"))


class Poller(Protocol):
    async def step(self) -> PollOutcome: ...


Handler = Callable[[InboxClaim, ChatRef], Awaitable[tuple[str, ...]]]


async def check_schema(path: Path) -> None:
    if not path.is_file():
        raise ConfigError("SQLite VK не найдена; запустите штатный мигратор заранее")
    conn = await aiosqlite.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        async with conn.execute("SELECT version FROM schema_migrations") as cur:
            versions = {row[0] for row in await cur.fetchall()}
        if not _SCHEMA <= versions:
            raise ConfigError("Не применены миграции SQLite VK 027/028")
        for table in ("vk_poll_cursor", "vk_inbox", "vk_operations"):
            async with conn.execute(f"SELECT 1 FROM {table} LIMIT 0"):
                pass
    except sqlite3.Error:
        raise ConfigError("Не удалось подтвердить схему SQLite VK") from None
    finally:
        await conn.close()


async def _pause(stop: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), delay)
    except asyncio.TimeoutError:
        pass


class Workers:
    def __init__(
        self, *, store: ScopedStore, inbox: SQLiteInbox, operations: SQLiteOperations,
        replies: ReplyQueue, feed: FeedCapture, client: Client, policy: RuntimePolicy,
        handler: Handler | None = None, clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.inbox = inbox
        self.operations = operations
        self.replies = replies
        self.feed = feed
        self.client = client
        self.policy = policy
        self.handler = handler
        self.clock = clock

    @property
    def group_id(self) -> int:
        return self.store.bot_id

    async def poll(self, poller: Poller, stop: asyncio.Event) -> None:
        delay = 0.25
        while not stop.is_set():
            try:
                outcome = await poller.step()
            except VkAuthError:
                raise
            except (LongPollError, VkTransientError, sqlite3.OperationalError):
                logger.warning("VK: temporary Long Poll failure")
                await _pause(stop, delay * random.uniform(0.75, 1.25))
                delay = min(delay * 2, 20)
                continue
            delay = 0.25
            if outcome is PollOutcome.FENCED:
                raise RuntimeError("VK Long Poll lease lost")
            if outcome is PollOutcome.GAP:
                logger.warning("VK: Long Poll gap; coverage incomplete")
            if outcome is PollOutcome.BACKPRESSURE:
                await _pause(stop, 1)

    async def renew(self, lease: PollLease, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await _pause(stop, _RENEW_INTERVAL)
            if not stop.is_set() and not await self.inbox.renew(lease, ttl_seconds=_POLL_LEASE):
                raise RuntimeError("VK Long Poll lease lost")

    def _peer_kind(self, claim: InboxClaim) -> PeerKind | None:
        author = claim.event.native_author_id
        if claim.peer_id in self.policy.peers and claim.peer_id > CHAT_BASE:
            return "conversation"
        if (
            self.policy.direct_messages and 0 < claim.peer_id < CHAT_BASE
            and claim.peer_id == author
        ):
            return "dm"
        return None

    async def handle(self, claim: InboxClaim) -> None:
        event = claim.event
        if claim.group_id != self.group_id or self.client.auth_code is not None:
            return
        kind = self._peer_kind(claim)
        if (
            kind is None or event.native_author_id <= 0
            or not isinstance(event, (IncomingMessage, ButtonPress))
        ):
            await self.inbox.finish(claim)
            return
        if isinstance(event, ButtonPress):
            if not self.policy.commands or self.handler is None:
                await self.inbox.finish(claim)
                return
            await neutral_ack(self.client, claim, clock=self.clock)
            chat = await self.store.resolve_chat(claim.peer_id)
        elif kind == "conversation" or self.policy.commands and self.handler is not None:
            chat = await self.store.allocate_chat(claim.peer_id, kind)
        else:
            chat = None
        if chat is None:
            await self.inbox.finish(claim)
            return
        if isinstance(event, IncomingMessage):
            await self.feed.capture(chat, event)
        if (
            self.policy.commands and self.handler is not None
            and claim.received_at + 90 > self.clock()
        ):
            response = await self.handler(claim, chat)
            await self.replies.complete(claim, response)
        else:
            await self.inbox.finish(claim)

    async def process(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.client.auth_code is not None:
                raise VkAuthError(self.client.auth_code)
            claim = await self.inbox.claim(self.group_id, ttl_seconds=_CLAIM_TTL)
            if claim is None:
                await _pause(stop, _IDLE_INTERVAL)
                continue
            if stop.is_set():
                await self.inbox.release_claim(claim)
                return
            try:
                await asyncio.wait_for(self.handle(claim), _HANDLER_TIMEOUT)
            except VkAuthError:
                raise
            except (asyncio.TimeoutError, VkError, ValueError):
                # Do not retry a command after a potentially committed local action.
                await self.inbox.finish(claim, failed=True)
                logger.warning("VK: inbox handler did not finish normally")

    async def send(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.client.auth_code is not None:
                raise VkAuthError(self.client.auth_code)
            claim = await self.operations.claim(self.group_id, ttl_seconds=_CLAIM_TTL)
            if claim is None:
                await _pause(stop, _IDLE_INTERVAL)
                continue
            op = claim.operation
            chat = await self.store.resolve_chat(op.peer_id) if op.peer_id > 0 else None
            allowed = chat is not None and (
                chat.peer_kind == "conversation" and op.peer_id in self.policy.peers
                or chat.peer_kind == "dm" and self.policy.direct_messages
            )
            if stop.is_set():
                await self.operations.release_claim(claim)
                return
            dispatch = await self.operations.begin_dispatch(claim)
            if dispatch is None:
                continue
            outcome = OperationStatus.FAILED
            if allowed and op.method == "messages.send" and self.policy.commands:
                try:
                    result = await self.client.call(op.method, dispatch.params)
                except VkFatalError as error:
                    if isinstance(error, VkAuthError):
                        await self.operations.finish(dispatch.claim, outcome=outcome)
                        raise
                except VkError:
                    outcome = OperationStatus.UNKNOWN
                else:
                    outcome = (
                        OperationStatus.SUCCEEDED if type(result) is int and result > 0
                        else OperationStatus.UNKNOWN
                    )
            if not await self.operations.finish(dispatch.claim, outcome=outcome):
                logger.warning("VK: operation completion was fenced")

    async def maintain(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.inbox.prune(self.group_id)
            await self.operations.reap(self.group_id)
            await self.operations.prune(self.group_id)
            await _pause(stop, 60)


async def _supervise(
    workers: Workers, poller: Poller, lease: PollLease, stop: asyncio.Event,
) -> None:
    poll = asyncio.create_task(workers.poll(poller, stop))
    leader = asyncio.create_task(workers.renew(lease, stop))
    jobs = {asyncio.create_task(workers.process(stop)), asyncio.create_task(workers.maintain(stop))}
    if workers.policy.commands:
        jobs.add(asyncio.create_task(workers.send(stop)))
    signal = asyncio.create_task(stop.wait())
    tasks = {poll, leader, signal, *jobs}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        stop.set()
        for task in (poll, leader, signal):
            task.cancel()
        _, pending = await asyncio.wait(jobs, timeout=_SHUTDOWN_GRACE)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_vk(
    config: VKConfig, policy: RuntimePolicy, stop: asyncio.Event, *,
    check_only: bool = False,
) -> int:
    if not config.enabled:
        logger.info("VK: disabled")
        return 0
    group_id = config.group_id
    if group_id is None:
        raise ConfigError("Не задан SHIELD_VK_GROUP_ID")
    await check_schema(config.database_path)
    store = await ScopedStore.open(config.database_path, bot_id=group_id)
    publisher = None
    try:
        if config.feed_webhook_secret:
            publisher = FeedPublisher("http://127.0.0.1:8090", config.feed_webhook_secret,
                                      vk_bot_id=group_id)
        async with aiohttp.ClientSession(
            trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as http:
            client = VkClient(http, config.token)
            readiness = await probe_readiness(client, group_id)
            if not readiness.configured:
                logger.error("VK: settings not ready (%s)", readiness.issue)
                return 1
            if check_only:
                logger.info("VK: settings verified; delivery and effects not verified")
                return 0
            inbox = SQLiteInbox(config.database_path)
            lease = await inbox.acquire(group_id, ttl_seconds=_POLL_LEASE)
            if lease is None:
                logger.error("VK: another Long Poll leader is active")
                return 1
            try:
                workers = Workers(
                    store=store, inbox=inbox, operations=SQLiteOperations(config.database_path),
                    replies=ReplyQueue(config.database_path), client=client, policy=policy,
                    feed=FeedCapture(config.database_path, bot_id=group_id, peers=policy.peers,
                                     publisher=publisher),
                )
                async with LongPoll(client, inbox, lease) as poller:
                    await _supervise(workers, poller, lease, stop)
            finally:
                await inbox.release(lease)
    finally:
        if publisher is not None:
            await publisher.close()
        await store.close()
    return 0
