"""Own the VK process, Long Poll lease, and bounded SQLite workers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import secrets
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import aiohttp
import aiosqlite

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox
from app.db.vk_storage.moderation import ModerationRecords
from app.db.vk_storage.operations import Operation, OperationStatus, SQLiteOperations, operation_key
from app.db.vk_storage.review import ReviewRecords
from app.db.vk_storage.scoped import ChatRef, PeerKind, ScopedStore
from app.services.feed_delivery import FeedPublisher
from app.texts import queue as queue_text
from app.utils.settings import DEFAULT_NOTICE_TTL, ConfigError
from app.vk.config import VKConfig
from app.vk.domain.avatars import POLL_SECONDS as AVATAR_INTERVAL
from app.vk.domain.avatars import AvatarRefresh
from app.vk.domain.branding import Branding
from app.vk.domain.cases import CaseDelivery, PrivateCases
from app.vk.domain.chat_rules import ChatRules
from app.vk.domain.commands import LINK_CHAT, match_command
from app.vk.domain.delivery import (
    LINK_REPLY_PREFIX,
    REPLY_TTL,
    SCOPED_REPLY_PREFIX,
    Client,
    LogProbe,
    MenuReply,
    ReplyQueue,
    ReviewNotice,
    delivered_cmid,
    follow_up_in_scope,
    neutral_ack,
    observe_outgoing,
    observe_own_edit,
    reply_key,
)
from app.vk.domain.effects import (
    DM_RESULT_PREFIX,
    MANUAL_RESULT_PREFIX,
    SANCTION_METHODS,
    EffectCapabilities,
    EffectStatus,
    SanctionExecutor,
    dm_result_in_scope,
    update_sanction_audit,
)
from app.vk.domain.exports import (
    CSV_TITLE,
    EXPORT_UNAVAILABLE,
    CsvUpload,
    ExportDelivery,
    Exports,
    attachment,
    upload_file_key,
    valid_upload_host,
)
from app.vk.domain.feed import FeedCapture, sent_message_ids
from app.vk.domain.feed_actions import FeedActionConsumer
from app.vk.domain.feed_effects import FeedEffects
from app.vk.domain.feed_grants import REFRESH_INTERVAL as FEED_GRANT_INTERVAL
from app.vk.domain.feed_grants import FeedGrantObserver
from app.vk.domain.feed_names import POLL_SECONDS as FEED_NAME_INTERVAL
from app.vk.domain.feed_names import FeedNames
from app.vk.domain.history import HISTORY_REPLY_PREFIX, History
from app.vk.domain.local_modes import LocalModes
from app.vk.domain.logs import LogRoutes
from app.vk.domain.media import MediaWorker, valid_cdn_host
from app.vk.domain.membership import Directory, is_human
from app.vk.domain.moderation import Moderator
from app.vk.domain.pending_deletes import PendingDeletes, update_pending_delete
from app.vk.domain.pin_state import PinState
from app.vk.domain.portal import PortalReply, PortalStore
from app.vk.domain.presentation import template
from app.vk.domain.rating import JOIN_RATING_PREFIX, ChatRating
from app.vk.domain.relief import Relief
from app.vk.domain.reports import Reports
from app.vk.domain.review import Reviews
from app.vk.domain.roster import Roster
from app.vk.domain.router import Response, Router
from app.vk.domain.sanctions import ManualSanctions
from app.vk.domain.settings import ChatSettings
from app.vk.domain.warnings import Warnings
from app.vk.transport.capabilities import probe_chat_capabilities, probe_readiness
from app.vk.transport.client import VkClient
from app.vk.transport.errors import VkAuthError, VkError, VkFatalError, VkTransientError
from app.vk.transport.events import (
    CHAT_BASE,
    ButtonPress,
    DirectMessagePermission,
    IncomingEdit,
    IncomingMessage,
    OutgoingMessage,
    ServiceAction,
)
from app.vk.transport.inbox import PollLease
from app.vk.transport.long_poll import LongPoll, LongPollError, PollOutcome

logger = logging.getLogger(__name__)
_POLL_LEASE = 45
_RENEW_INTERVAL = 10
_CLAIM_TTL = 45
_HANDLER_TIMEOUT = 15
_SHUTDOWN_GRACE = 8
_IDLE_INTERVAL = 0.25
_RECENT_DM_DENIALS = 4096
_MODERATION_FLAGS = {
    "delete": "delete_for_all", "kick": "kick", "pin": "pin", "unpin": "unpin",
    "message_stream": "full_message_stream", "join_stream": "verified_join_stream",
    "raid": "raid_kick",
}
_SCHEMA = frozenset({
    "027_vk_scope", "028_vk_ingress", "029_vk_report_scope", "030_portal_identity_links",
    "031_vk_feed_names", "032_vk_feed_grants",
})


def _update_operation_audit(conn: sqlite3.Connection, op: Operation) -> None:
    update_sanction_audit(conn, op)
    update_pending_delete(conn, op)


@dataclass(frozen=True, slots=True)
class RuntimePolicy:
    peers: frozenset[int] = frozenset()
    direct_messages: bool = False
    commands: bool = False
    shortname: str | None = None
    branding_owner: int | None = None
    csv_upload_host: str | None = None
    media_cdn_hosts: frozenset[str] = frozenset()
    moderation_grants: tuple[tuple[int, EffectCapabilities], ...] = ()
    self_service: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RuntimePolicy:
        raw = env.get("SHIELD_VK_CONVERSATION_PEERS", "").strip()
        parts = [part.strip() for part in raw.split(",")] if raw else []
        if len(parts) > 256 or any(
            not value.isascii() or not value.isdecimal() or len(value) > 16
            or not CHAT_BASE < int(value) < 2**52 for value in parts
        ):
            raise ConfigError("SHIELD_VK_CONVERSATION_PEERS: ожидаются VK peer ID бесед")

        def flag(key: str, *, default: bool = False) -> bool:
            value = env.get(key, str(default)).strip().lower()
            if value not in {"true", "false"}:
                raise ConfigError(f"{key}: ожидается true/false")
            return value == "true"

        shortname = env.get("SHIELD_VK_SHORTNAME", "").strip()
        if shortname and not re.fullmatch(r"[A-Za-z0-9_.]{1,64}", shortname):
            raise ConfigError("SHIELD_VK_SHORTNAME: ожидается короткое имя сообщества")
        owner = env.get("SHIELD_VK_BRANDING_OWNER_ID", "").strip()
        if owner and (not re.fullmatch(r"[0-9]{1,10}", owner) or not 0 < int(owner) < CHAT_BASE):
            raise ConfigError("SHIELD_VK_BRANDING_OWNER_ID: ожидается ID пользователя VK")
        upload_host = env.get("SHIELD_VK_CSV_UPLOAD_HOST", "").strip().lower()
        if upload_host and not valid_upload_host(upload_host):
            raise ConfigError("SHIELD_VK_CSV_UPLOAD_HOST: ожидается точный хост загрузки VK")
        raw_hosts = env.get("SHIELD_VK_MEDIA_CDN_HOSTS", "").strip()
        hosts = [host.strip().lower() for host in raw_hosts.split(",")] if raw_hosts else []
        if len(hosts) > 32 or any(not valid_cdn_host(host) for host in hosts):
            raise ConfigError("SHIELD_VK_MEDIA_CDN_HOSTS: ожидаются точные имена VK CDN")
        peers = frozenset(map(int, parts))
        self_service = flag("SHIELD_VK_SELF_SERVICE")
        commands = flag("SHIELD_VK_COMMANDS", default=self_service)
        grants = {}
        key = "SHIELD_VK_MODERATION_GRANTS"
        raw_grants = env.get(key, "").strip()
        entries = raw_grants.split(",") if raw_grants else []
        if len(entries) > len(peers) or entries and not commands:
            raise ConfigError(f"{key}: нужны разрешённые беседы и SHIELD_VK_COMMANDS=true")
        for entry in entries:
            match = re.fullmatch(
                r"([0-9]{1,16}):([1-9][0-9]{0,18}):([a-z_+]{1,100})", entry.strip(),
            )
            if match is None:
                raise ConfigError(f"{key}: ожидается peer_id:org_id:действие+действие")
            peer, org = int(match[1]), int(match[2])
            flags = match[3].split("+")
            if (peer not in peers or peer in grants or org >= 2**63
                    or len(set(flags)) != len(flags) or set(flags) - _MODERATION_FLAGS.keys()):
                raise ConfigError(f"{key}: неверная область или список действий")
            if "raid" in flags and not {"kick", "message_stream", "join_stream"} <= set(flags):
                raise ConfigError(f"{key}: raid требует kick+message_stream+join_stream")
            grants[peer] = EffectCapabilities(
                **{_MODERATION_FLAGS[action]: True for action in flags}, org_id=org,
                pin_org_id=org if {"pin", "unpin"} & set(flags) else None,
            )
        return cls(peers, flag("SHIELD_VK_DIRECT_MESSAGES", default=self_service), commands,
                   shortname or None, int(owner) if owner else None, upload_host or None,
                   frozenset(hosts), tuple(grants.items()), self_service)


class Poller(Protocol):
    async def step(self) -> PollOutcome: ...


Handler = Callable[[InboxClaim, ChatRef], Awaitable[Response]]


def _send_reply_cmid(params: Mapping, peer_id: int) -> int | None:
    raw = params.get("forward")
    try:
        reply = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return None
    if not isinstance(reply, dict) or reply.get("peer_id") != peer_id or reply.get("is_reply") != 1:
        return None
    ids = reply.get("conversation_message_ids")
    if isinstance(ids, list) and len(ids) == 1 and type(ids[0]) is int and 0 < ids[0] < 2**63:
        return ids[0]
    return None


async def check_schema(path: Path) -> None:
    if not path.is_file():
        raise ConfigError("SQLite VK не найдена; запустите штатный мигратор заранее")
    conn = await aiosqlite.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        async with conn.execute("SELECT version FROM schema_migrations") as cur:
            versions = {row[0] for row in await cur.fetchall()}
        if not _SCHEMA <= versions:
            raise ConfigError("Не применены миграции SQLite VK 027–032")
        async with conn.execute("SELECT org_id FROM reports LIMIT 0"):
            pass
        async with conn.execute("SELECT last_live_poll_at FROM vk_poll_cursor LIMIT 0"):
            pass
        for table in ("vk_poll_cursor", "vk_inbox", "vk_operations", "portal_identity_codes",
                      "vk_feed_names", "vk_feed_grants"):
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
        handler: Handler | None = None, feed_actions: FeedActionConsumer | None = None,
        private_cases: PrivateCases | None = None,
        exports: Exports | None = None,
        upload_csv: Callable[[object, bytes], Awaitable[str]] | None = None,
        history: History | None = None,
        rating: ChatRating | None = None,
        local_modes: LocalModes | None = None,
        sanctions: SanctionExecutor | None = None,
        pending_deletes: PendingDeletes | None = None,
        media: MediaWorker | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.inbox = inbox
        self.operations = operations
        self.replies = replies
        self.feed = feed
        self.client = client
        self.policy = policy
        self.handler = handler
        self.feed_actions = feed_actions
        self.private_cases = private_cases
        self.exports = exports
        self.upload_csv = upload_csv
        self.history = history
        self.rating = rating
        self.local_modes = local_modes
        self.sanctions = sanctions
        self.pending_deletes = pending_deletes
        self.media = media
        self.avatars: AvatarRefresh | None = None
        self.feed_names: FeedNames | None = None
        self.feed_grants: FeedGrantObserver | None = None
        self.clock = clock
        self._menus: dict[str, tuple[float, MenuReply]] = {}
        self._log_probes: dict[str, tuple[float, LogProbe]] = {}
        self._dm_denials: OrderedDict[int, float] = OrderedDict()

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

    async def _connect_new_chat(self, claim: InboxClaim) -> None:
        event = claim.event
        if (self.policy.commands and self.handler is not None
                and type(event) is IncomingMessage and is_human(event.native_author_id)
                and event.bot_id == self.group_id and event.native_peer_id == claim.peer_id
                and self.clock() < claim.received_at + REPLY_TTL):
            match = match_command(event.text, self.policy.shortname)
            if match is not None and match.spec is LINK_CHAT:
                chat = await self.store.allocate_chat(claim.peer_id, "conversation")
                response = await self.handler(claim, chat)
                if isinstance(response, tuple) and all(isinstance(part, str) for part in response):
                    # The portal commits the successful reply itself with the binding.
                    await self.replies.complete_link(claim, response)
                    return
        await self.inbox.finish(claim)

    async def handle(self, claim: InboxClaim) -> None:
        event = claim.event
        if claim.group_id != self.group_id or self.client.auth_code is not None:
            return
        if not await self.inbox.owns_claim(claim):
            return
        kind = self._peer_kind(claim)
        chat = None
        if kind is None and self.policy.self_service and CHAT_BASE < claim.peer_id < 2**52:
            chat = await self.store.resolve_feed_chat(
                claim.peer_id, include_disabled=isinstance(event, ServiceAction),
            )
            if chat is None:
                await self._connect_new_chat(claim)
                return
            kind = "conversation"
        if isinstance(event, (OutgoingMessage, IncomingEdit)):
            if isinstance(event, OutgoingMessage) and kind == "conversation":
                chat = chat or await self.store.resolve_chat(claim.peer_id)
                if chat is not None:
                    await self.feed.capture(chat, claim)
            own_dm = self.policy.direct_messages and 0 < claim.peer_id < CHAT_BASE
            if self.policy.commands and (kind == "conversation" or own_dm):
                observe = (
                    observe_outgoing if isinstance(event, OutgoingMessage) else observe_own_edit
                )
                await observe(self.operations, claim)
            await self.inbox.finish(claim)
            return
        if isinstance(event, DirectMessagePermission):
            if kind == "dm" and await self.replies.observe_dm_permission(claim):
                self._dm_denials.pop(claim.peer_id, None)
                if not event.allowed:
                    self._dm_denials[claim.peer_id] = self.clock() + REPLY_TTL
                    if len(self._dm_denials) > _RECENT_DM_DENIALS:
                        self._dm_denials.popitem(last=False)
            else:
                await self.inbox.finish(claim)
            return
        if (
            kind is None or not isinstance(event, (IncomingMessage, ButtonPress, ServiceAction))
            or isinstance(event, ButtonPress) and event.native_author_id <= 0
        ):
            await self.inbox.finish(claim)
            return
        if isinstance(event, ServiceAction):
            if (kind == "conversation" and self.policy.commands and self.handler is not None
                    and claim.received_at + REPLY_TTL > self.clock()):
                chat = chat or await self.store.resolve_chat(claim.peer_id)
                if chat is not None:
                    await self.handler(claim, chat)
            await self.inbox.finish(claim)
            return
        if isinstance(event, ButtonPress):
            if not self.policy.commands or self.handler is None:
                await self.inbox.finish(claim)
                return
            await neutral_ack(self.client, claim, clock=self.clock)
            chat = chat or await self.store.resolve_chat(claim.peer_id)
        elif chat is None and (kind == "conversation" or self.policy.commands and self.handler is not None):
            chat = await self.store.allocate_chat(claim.peer_id, kind)
        if chat is None:
            await self.inbox.finish(claim)
            return
        if isinstance(event, IncomingMessage):
            notice = await self.feed.capture(chat, claim)
            if notice is not None and self.media is not None:
                self.media.schedule(chat, claim, notice)
        if (
            self.policy.commands and self.handler is not None
            and claim.received_at + REPLY_TTL > self.clock()
        ):
            response = await self.handler(claim, chat)
            if isinstance(response, PortalReply):
                await self._send_sensitive(claim, response)
            elif isinstance(response, ReviewNotice):
                await self._queue_review_notice(claim, response)
            elif isinstance(response, CaseDelivery):
                await self._deliver_case(claim, response)
            elif isinstance(response, ExportDelivery):
                await self._deliver_export(claim, response)
            elif isinstance(response, LogProbe):
                deadline = claim.received_at + REPLY_TTL
                self._menus[response.key] = (deadline, response.menu)
                self._log_probes[response.key] = (deadline, response)
                committed = False
                try:
                    committed = await response.commit()
                finally:
                    if not committed:
                        self._menus.pop(response.key, None)
                        self._log_probes.pop(response.key, None)
                if not committed:
                    await self.inbox.finish(claim)
            elif event.native_author_id > 0:
                menu = response[0] if response and isinstance(response[0], MenuReply) else None
                key = reply_key(claim, 0) if menu is not None else None
                if menu is not None:
                    self._menus[key] = (claim.received_at + REPLY_TTL, menu)
                try:
                    committed = await self.replies.complete(claim, response)
                except BaseException:
                    self._menus.pop(key, None)
                    raise
                if not committed:
                    self._menus.pop(key, None)
            else:
                await self.inbox.finish(claim)
        else:
            await self.inbox.finish(claim)

    async def _queue_review_notice(self, claim: InboxClaim, notice: ReviewNotice) -> None:
        # A committed review is authoritative; this short-lived notification is best effort.
        deadline = claim.received_at + REPLY_TTL
        if deadline <= self.clock() or (notice.peer_id not in self.policy.peers and not (
            self.policy.self_service and await self.store.resolve_feed_chat(notice.peer_id)
        )):
            return
        source = str(notice.event_id)
        if notice.recovery:
            source = f"{source}:{claim.delivery_key}"
        key = operation_key("vk-review-notice", source, "send", notice.peer_id)
        self._menus[key] = (deadline, notice.menu)
        params = dict(peer_ids=[notice.peer_id], message=notice.menu.text,
                      dont_parse_links=1, disable_mentions=1)
        if notice.menu.keyboard is not None:
            params["keyboard"] = notice.menu.keyboard
        try:
            def enqueue(conn: sqlite3.Connection, now: float) -> bool:
                if now >= deadline or (notice.recovery
                                       and not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                    return False
                op = SQLiteOperations.put_in_transaction(
                    conn, now, self.group_id, key, peer_id=notice.peer_id, method="messages.send",
                    params=params, deadline=deadline, max_attempts=1,
                )
                return op.status is OperationStatus.QUEUED

            if not await self.operations._run(enqueue):
                self._menus.pop(key, None)
        except BaseException:
            self._menus.pop(key, None)
            raise

    async def _send_sensitive(self, claim: InboxClaim, reply: PortalReply) -> None:
        peer = claim.peer_id
        if (
            not reply.sensitive or reply.choices or self._peer_kind(claim) != "dm"
            or reply.peer_id != peer or claim.received_at + REPLY_TTL <= self.clock()
        ):
            await self.inbox.finish(claim, failed=True)
            return
        # At-most-once: the portal committed the code and consumed the input together.
        # If the process exits now, the user can request a fresh address-bound code.
        if not reply.take_delivery(claim):
            return
        try:
            if await self._dm_allowed(peer) and claim.received_at + REPLY_TTL > self.clock():
                await self._send_private_text(peer, reply.text)
        except VkAuthError:
            raise
        except VkError:
            logger.warning("VK: private portal delivery not confirmed")

    def _dm_possible(self, peer: int) -> bool:
        return (self.policy.direct_messages and 0 < peer < CHAT_BASE
                and self._dm_denials.get(peer, 0) <= self.clock())

    async def _dm_allowed(self, peer: int) -> bool:
        if not self._dm_possible(peer):
            return False
        allowed = await self.client.call("messages.isMessagesFromGroupAllowed", {
            "group_id": self.group_id, "user_id": peer,
        })
        return (self._dm_possible(peer) and isinstance(allowed, dict)
                and type(allowed.get("is_allowed")) is int
                and allowed["is_allowed"] == 1)

    async def _send_private_text(self, peer: int, text: str) -> object:
        return await self.client.call("messages.send", {
            "peer_id": peer, "message": text, "dont_parse_links": 1,
            "disable_mentions": 1, "random_id": secrets.randbelow(2**31 - 1) + 1,
        })

    async def _deliver_case(self, claim: InboxClaim, response: CaseDelivery) -> None:
        if response.review is not None:
            # Reissue with fresh server handles, never restore unauthenticated callbacks.
            await self._queue_review_notice(claim, response.review)
        if self.private_cases is None:
            await self.replies.complete(claim, response.public)
            return
        peer = claim.event.native_author_id
        try:
            allowed = await self._dm_allowed(peer)
        except VkAuthError:
            raise
        except VkError:
            allowed = False
        delivery = await self.private_cases.consume(claim, response, private_allowed=allowed)
        if delivery is None:
            await self.inbox.finish(claim)
            return
        has_text, parts = delivery
        note = ""
        try:
            for part in parts:
                if not await self.private_cases.authorize(claim, response):
                    return
                if not self._dm_possible(peer):
                    break
                result = await self._send_private_text(peer, part)
                if type(result) is not int or result <= 0:
                    raise VkError("VK case send not confirmed")
            else:
                if parts:
                    note = queue_text.CASE_TEXT_IN_DM
            if has_text and not note:
                note = queue_text.CASE_TEXT_NO_DM
        except VkAuthError:
            raise
        except VkError:
            logger.warning("VK: private case delivery not confirmed")
            note = "Не удалось подтвердить доставку текста в личку."
        public = response.public
        if note and public:
            public = (*public[:-1], public[-1] + "\n" + note)
        await self.replies.follow_up(claim, response.source, response.org_id, public)

    async def _deliver_export(self, claim: InboxClaim, response: ExportDelivery) -> None:
        exports, upload = self.exports, self.upload_csv
        peer = claim.event.native_author_id
        consumed = False
        if exports is None or upload is None:
            await self.replies.complete(claim, (EXPORT_UNAVAILABLE,))
            return
        try:
            if not await self._dm_allowed(peer):
                await self.replies.complete(claim, (queue_text.EXPORT_NO_DM.replace(
                    "в группе", "в беседе VK",
                ),))
                return
            data = await exports.consume(claim, response)
            consumed = data is not None
            if data is None or not await exports.authorize(claim, response):
                return
            if not data.body:
                await self.replies.follow_up(claim, response.source, response.org_id,
                                             (queue_text.EXPORT_EMPTY,))
                return

            server = await self.client.call("docs.getMessagesUploadServer", {
                "type": "doc", "peer_id": peer,
            })
            endpoint = server.get("upload_url") if isinstance(server, dict) else None
            if (not await self._dm_allowed(peer) or not await exports.authorize(claim, response)
                    or not self._dm_possible(peer)):
                return
            file_key = await upload(endpoint, data.body)
            if (not upload_file_key(file_key) or not await exports.authorize(claim, response)
                    or not self._dm_possible(peer)):
                return
            doc = attachment(await self.client.call("docs.save", {
                "file": file_key, "title": CSV_TITLE,
            }))
            if doc is None:
                raise VkError("VK CSV document not confirmed")
            if (not await self._dm_allowed(peer) or not await exports.authorize(claim, response)
                    or not self._dm_possible(peer)):
                return
            truncated = (queue_text.EXPORT_TRUNCATED.format(limit=response.args.row_limit)
                         if data.truncated else "")
            caption = template(queue_text.EXPORT_CAPTION.format(
                chat_id=response.source.native_peer_id, days=max(1, response.args.seconds // 86400),
                rows=data.rows, truncated=truncated,
            ))
            result = await self.client.call("messages.send", {
                "peer_id": peer, "message": caption, "attachment": doc,
                "dont_parse_links": 1, "disable_mentions": 1,
                "random_id": secrets.randbelow(2**31 - 1) + 1,
            })
            if type(result) is not int or result <= 0:
                raise VkError("VK CSV send not confirmed")
            await self.replies.follow_up(claim, response.source, response.org_id,
                                         (template(queue_text.EXPORT_SENT),))
        except VkAuthError:
            raise
        except VkError:
            logger.warning("VK: private export delivery not confirmed")
            if consumed and await exports.authorize(claim, response):
                await self.replies.follow_up(claim, response.source, response.org_id, (
                    "Не удалось подтвердить доставку журнала в личку.",
                ))
        finally:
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
            except (sqlite3.Error, MemoryError):
                # Infrastructure failures must stop the worker rather than discard input.
                raise
            except Exception:
                # Do not retry a command after a potentially committed local action.
                await self.inbox.finish(claim, failed=True)
                request_id = hashlib.sha256(claim.delivery_key.encode()).hexdigest()[:12]
                logger.warning("VK: inbox handler did not finish normally (request=%s)", request_id)

    async def send(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if self.client.auth_code is not None:
                raise VkAuthError(self.client.auth_code)
            claim = await self.operations.claim(
                self.group_id, ttl_seconds=_CLAIM_TTL, method="messages.send",
            )
            if claim is None:
                await _pause(stop, _IDLE_INTERVAL)
                continue
            op = claim.operation
            chat = await self.store.resolve_chat(op.peer_id) if op.peer_id > 0 else None
            settings = await self.store.get_chat(chat) if chat is not None else None
            dm = chat is not None and chat.peer_kind == "dm"
            dynamic = (self.policy.self_service and chat is not None and chat.peer_kind == "conversation"
                       and op.peer_id not in self.policy.peers)
            org_id = await self.feed.active_org(chat) if dynamic and settings and settings.enabled else None
            setup_reply = dynamic and op.operation_key.startswith(LINK_REPLY_PREFIX)
            allowed = self.policy.commands and settings is not None and settings.enabled and (
                chat.peer_kind == "conversation" and (
                    op.peer_id in self.policy.peers or org_id is not None or setup_reply
                )
                or dm and self._dm_possible(op.peer_id)
            )
            if stop.is_set():
                await self.operations.release_claim(claim)
                return
            menu_entry = self._menus.get(op.operation_key)
            if allowed and menu_entry is not None and menu_entry[1].authorize is not None:
                allowed = await menu_entry[1].authorize()
            if allowed and dm and not stop.is_set():
                try:
                    allowed = await self._dm_allowed(op.peer_id)
                except VkAuthError:
                    await self.operations.release_claim(claim)
                    raise
                except VkError:
                    allowed = False
            if allowed and op.operation_key.startswith(HISTORY_REPLY_PREFIX):
                allowed = self.history is not None and await self.history.allows_delivery(op)
            expiry_notice = LocalModes.is_expiry_notice(op)
            join_notice = op.operation_key.startswith(JOIN_RATING_PREFIX)
            dm_result = op.operation_key.startswith((DM_RESULT_PREFIX, MANUAL_RESULT_PREFIX))
            scoped_reply = op.operation_key.startswith(SCOPED_REPLY_PREFIX)
            log_entry = self._log_probes.get(op.operation_key)
            log_probe = log_entry[1] if log_entry and log_entry[0] > self.clock() else None
            modes = self.local_modes
            notice = modes.notice_context(op) if expiry_notice and modes is not None else None
            if expiry_notice:
                allowed = (allowed and modes is not None and notice is not None
                           and await modes.authorize_notice(op))
            if allowed and chat is not None and not dm and not dynamic:
                org_id = await self.feed.active_org(chat)
            if not allowed:
                org_id = None
            if stop.is_set():
                await self.operations.release_claim(claim)
                return

            def authorize(
                conn: sqlite3.Connection, now: float, *,
                allowed: bool = allowed, modes: LocalModes | None = modes, op: Operation = op,
                join_notice: bool = join_notice, dm_result: bool = dm_result,
                scoped_reply: bool = scoped_reply, log_probe: LogProbe | None = log_probe,
            ) -> bool:
                if dynamic and not setup_reply and (not allowed or conn.execute(
                    """SELECT 1 FROM chats c JOIN message_feed_groups g USING (platform, chat_id)
                       JOIN portal_orgs o ON o.id = c.org_id
                       WHERE c.platform = 'vk' AND c.bot_id = ? AND c.native_peer_id = ?
                         AND c.peer_kind = 'conversation' AND c.enabled = 1 AND c.org_id = ?""",
                    (op.group_id, op.peer_id, org_id),
                ).fetchone() is None):
                    return False
                if scoped_reply:
                    return allowed and follow_up_in_scope(conn, now, op)
                if log_probe is not None:
                    return allowed and log_probe.authorize_scope(conn, now)
                if dm_result:
                    return allowed and dm_result_in_scope(conn, now, op)
                if join_notice:
                    return (allowed and self.rating is not None
                            and self.rating.join_notice_in_scope(conn, now, op))
                if expiry_notice:
                    return allowed and modes is not None and modes.notice_in_scope(conn, now, op)
                return allowed

            fenced = (dynamic or expiry_notice or join_notice or dm_result or scoped_reply
                      or log_probe is not None)
            dispatch = await self.operations.begin_dispatch(
                claim, authorize=authorize if fenced else None,
            )
            self._log_probes.pop(op.operation_key, None)
            if dispatch is None:
                if log_probe is not None:
                    self._menus.pop(op.operation_key, None)
                    await log_probe.complete(OperationStatus.FAILED)
                continue
            outcome = OperationStatus.FAILED
            params = dispatch.params
            menu_entry = self._menus.pop(op.operation_key, None)
            temporary = notice is not None and "peer_ids" in params
            is_menu = not expiry_notice and "peer_ids" in params
            notice_wire_ok = True
            if temporary:
                peers = params["peer_ids"]
                notice_wire_ok = (isinstance(peers, list) and len(peers) == 1
                                  and type(peers[0]) is int and peers[0] == op.peer_id
                                  and "peer_id" not in params and "keyboard" not in params)
            elif expiry_notice:
                # Compatibility with expiry notices queued by the previous runner.
                peer = params.get("peer_id")
                notice_wire_ok = type(peer) is int and peer == op.peer_id
            cmid = None
            captured_result = None
            sent_at = int(self.clock())
            text = params.get("message")
            capture = org_id is not None and isinstance(text, str) and bool(text)
            request = params
            if capture and type(params.get("peer_id")) is int and params["peer_id"] == op.peer_id:
                # Singleton peer_ids returns a chat-local CMID even when the global ID is zero.
                request = {key: value for key, value in params.items() if key != "peer_id"}
                request["peer_ids"] = [op.peer_id]
            if (
                allowed and (not dm or self._dm_possible(op.peer_id))
                and notice_wire_ok
                and (not is_menu or menu_entry is not None and menu_entry[0] > self.clock())
            ):
                try:
                    result = await self.client.call(op.method, request)
                except VkFatalError as error:
                    if isinstance(error, VkAuthError):
                        await self.operations.finish(dispatch.claim, outcome=outcome)
                        raise
                except VkError:
                    outcome = OperationStatus.UNKNOWN
                else:
                    if temporary and notice is not None and self.pending_deletes is not None:
                        if await self.pending_deletes.finish_sent(
                            dispatch, result, chat=notice[0], org_id=notice[1],
                            ttl_seconds=DEFAULT_NOTICE_TTL,
                        ):
                            if capture:
                                await self.feed.capture_sent(
                                    chat, org_id=org_id, result=result, text=text,
                                    occurred_at=sent_at,
                                )
                        else:
                            logger.warning("VK: temporary notice completion was fenced")
                        continue
                    if capture:
                        captured_result = result
                    if temporary or (is_menu and menu_entry is not None):
                        cmid = delivered_cmid(result, op.peer_id)
                        outcome = (OperationStatus.SUCCEEDED if cmid is not None
                                   else OperationStatus.UNKNOWN)
                    elif request is params:
                        outcome = (OperationStatus.SUCCEEDED if type(result) is int and result > 0
                                   else OperationStatus.UNKNOWN)
                    else:
                        outcome = (OperationStatus.SUCCEEDED
                                   if sent_message_ids(result, op.peer_id) is not None
                                   else OperationStatus.UNKNOWN)
            if not await self.operations.finish(dispatch.claim, outcome=outcome):
                logger.warning("VK: operation completion was fenced")
            else:
                if log_probe is not None:
                    await log_probe.complete(outcome)
                if cmid is not None and menu_entry is not None and menu_entry[0] > self.clock():
                    menu_entry[1].bind(cmid)
                if capture and captured_result is not None:
                    await self.feed.capture_sent(
                        chat, org_id=org_id, result=captured_result, text=text, occurred_at=sent_at,
                        reply_cmid=_send_reply_cmid(params, op.peer_id),
                    )

    async def maintain(self, stop: asyncio.Event) -> None:
        started_at = self.clock()
        startup = True
        while not stop.is_set():
            now = self.clock()
            self._menus = {key: value for key, value in self._menus.items() if value[0] > now}
            self._log_probes = {
                key: item for key, item in self._log_probes.items() if item[0] > now
            }
            await self.inbox.prune(self.group_id)
            await self.feed.prune()
            if self.feed_names is not None:
                await self.feed_names.prune()
            await self.operations.reap(self.group_id)
            await self.operations.prune(self.group_id)
            if self.local_modes is not None:
                await self.local_modes.expire_due(
                    notify=self.policy.commands and not startup, silent_through=started_at,
                )
            startup = False
            await _pause(stop, 60)

    async def dispatch_sanctions(self, stop: asyncio.Event) -> None:
        if (self.sanctions is None and self.pending_deletes is None) or not self.policy.commands:
            return
        while not stop.is_set():
            if self.client.auth_code is not None:
                raise VkAuthError(self.client.auth_code)
            idle = True
            for method in SANCTION_METHODS:
                if stop.is_set():
                    return
                claim = await self.operations.claim(self.group_id, ttl_seconds=_CLAIM_TTL,
                                                    method=method)
                if claim is None:
                    continue
                if stop.is_set():
                    await self.operations.release_claim(claim)
                    return
                idle = False
                if self.pending_deletes is not None and self.pending_deletes.owns(claim.operation):
                    await self.pending_deletes.dispatch_claim(claim, stopping=stop.is_set)
                    continue
                if self.sanctions is None:
                    await self.operations.reject_claim(claim)
                    continue
                if claim.operation.peer_id in self.policy.peers or self.policy.self_service:
                    result = await self.sanctions.dispatch_claim(claim, stopping=stop.is_set)
                    if result.status is EffectStatus.DENIED and result.intent is None:
                        await self.sanctions.reject_claim(claim)
                else:
                    await self.sanctions.reject_claim(claim)
            if idle:
                await _pause(stop, _IDLE_INTERVAL)

    async def consume_feed_actions(self, stop: asyncio.Event) -> None:
        if self.feed_actions is None:
            return
        while not stop.is_set():
            if self.client.auth_code is not None:
                raise VkAuthError(self.client.auth_code)
            if not await self.feed_actions.run_once():
                await _pause(stop, _IDLE_INTERVAL)

    async def refresh_avatars(self, stop: asyncio.Event) -> None:
        if self.avatars is None:
            return
        while not stop.is_set():
            try:
                await self.avatars.refresh()
            except sqlite3.OperationalError:
                logger.warning("VK: avatar cache not updated")
            await _pause(stop, AVATAR_INTERVAL)

    async def refresh_feed_names(self, stop: asyncio.Event) -> None:
        if self.feed_names is None:
            return
        while not stop.is_set():
            try:
                await self.feed_names.refresh()
            except sqlite3.OperationalError:
                logger.warning("VK: feed names not updated")
            await _pause(stop, FEED_NAME_INTERVAL)

    async def refresh_feed_grants(self, stop: asyncio.Event) -> None:
        while self.feed_grants is not None and not stop.is_set():
            try:
                await self.feed_grants.refresh()
            except sqlite3.OperationalError:
                logger.warning("VK: panel action eligibility not refreshed")
            await _pause(stop, FEED_GRANT_INTERVAL)


async def _supervise(
    workers: Workers, poller: Poller, lease: PollLease, stop: asyncio.Event,
) -> None:
    poll = asyncio.create_task(workers.poll(poller, stop))
    leader = asyncio.create_task(workers.renew(lease, stop))
    jobs = {asyncio.create_task(workers.process(stop)), asyncio.create_task(workers.maintain(stop))}
    if workers.policy.commands:
        jobs.add(asyncio.create_task(workers.send(stop)))
        if workers.sanctions is not None or workers.pending_deletes is not None:
            jobs.add(asyncio.create_task(workers.dispatch_sanctions(stop)))
    if workers.feed_actions is not None:
        jobs.add(asyncio.create_task(workers.consume_feed_actions(stop)))
    if workers.avatars is not None:
        jobs.add(asyncio.create_task(workers.refresh_avatars(stop)))
    if workers.feed_names is not None:
        jobs.add(asyncio.create_task(workers.refresh_feed_names(stop)))
    if workers.feed_grants is not None:
        jobs.add(asyncio.create_task(workers.refresh_feed_grants(stop)))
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


async def _observe_startup_roles(
    client: Client, group_id: int, peers: frozenset[int], stop: asyncio.Event,
) -> None:
    observed = {True: 0, False: 0, None: 0}
    # Startup is bounded even when the lease is not yet being renewed.
    try:
        async with asyncio.timeout(_POLL_LEASE / 4):
            for peer in sorted(peers):
                if stop.is_set():
                    break
                caps = await probe_chat_capabilities(client, group_id, peer)
                observed[caps.admin_observed] += 1
    except TimeoutError:
        logger.info("VK: chat role observations incomplete; effects unverified")
    if peers:
        logger.info(
            "VK: observed chat roles (admin=%s non-admin=%s unknown=%s); effects unverified",
            observed[True], observed[False], observed[None],
        )


async def run_vk(
    config: VKConfig, policy: RuntimePolicy, stop: asyncio.Event, *,
    check_only: bool = False,
    approved_capabilities: Mapping[ChatRef, EffectCapabilities] | None = None,
) -> int:
    if not config.enabled:
        logger.info("VK: disabled")
        return 0
    group_id = config.group_id
    if group_id is None:
        raise ConfigError("Не задан SHIELD_VK_GROUP_ID")
    approved = {
        chat: caps for chat, caps in (approved_capabilities or {}).items()
        if chat.bot_id == group_id and chat.peer_kind == "conversation"
        and chat.native_peer_id in policy.peers
    }

    configured = dict(policy.moderation_grants)

    def capabilities(chat: ChatRef) -> EffectCapabilities:
        if (chat.platform != "vk" or chat.bot_id != group_id or chat.peer_kind != "conversation"
                or chat.native_peer_id not in policy.peers):
            return EffectCapabilities()
        return approved.get(chat) or configured.get(chat.native_peer_id, EffectCapabilities())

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
                await _observe_startup_roles(client, group_id, policy.peers, stop)
                logger.info("VK: settings verified; delivery and effects not verified")
                return 0
            inbox = SQLiteInbox(config.database_path)
            lease = await inbox.acquire(group_id, ttl_seconds=_POLL_LEASE)
            if lease is None:
                logger.error("VK: another Long Poll leader is active")
                return 1
            media = None
            try:
                await _observe_startup_roles(client, group_id, policy.peers, stop)
                operations = SQLiteOperations(
                    config.database_path, on_terminal=_update_operation_audit,
                )
                if policy.media_cdn_hosts and (policy.peers or policy.direct_messages or policy.self_service):
                    media = MediaWorker(
                        config.database_path, client, bot_id=group_id,
                        peers=None if policy.self_service else policy.peers,
                        cdn_hosts=policy.media_cdn_hosts, publisher=publisher,
                    )
                handler = None
                private_cases = None
                exports = None
                upload_csv = None
                history = None
                rating = None
                sanctions = None
                pending_deletes = None
                directory = Directory(client, store)
                grants = (FeedGrantObserver(config.database_path, directory, lease)
                          if policy.commands and policy.self_service else None)
                # Automatic and in-chat sanctions still require explicit chat/org grants.
                if policy.commands:
                    sanctions = SanctionExecutor(client, store, operations, directory=directory,
                                                  capabilities=capabilities, panel_grants=grants)
                feed_effects = FeedEffects(
                    client, directory, bot_id=group_id, capabilities=capabilities, live_grants=grants,
                )
                local_modes = LocalModes(config.database_path, directory, bot_id=group_id,
                                         peers=policy.peers, executor=sanctions)
                if sanctions is not None:
                    history = History(config.database_path)
                    rating = ChatRating(
                        config.database_path, bot_id=group_id, directory=directory,
                        join_stream=sanctions.supports_join_stream,
                    )
                    pending_deletes = PendingDeletes(
                        operations, client, bot_id=group_id, peers=policy.peers,
                        can_delete=lambda chat, org: sanctions.supports_action(
                            chat, deletes=True, org_id=org,
                        ),
                    )
                    private_cases = PrivateCases(config.database_path, directory)
                    if policy.direct_messages and policy.csv_upload_host:
                        exports = Exports(config.database_path, directory)
                        upload_csv = CsvUpload(http, policy.csv_upload_host)
                    records = ModerationRecords(config.database_path)
                    reviews = Reviews(store, directory, ReviewRecords(config.database_path),
                                      peers=policy.peers, linked_peers=policy.self_service,
                                      executor=sanctions)
                    handler = Router(
                        store, directory, Moderator(
                            store, directory=directory, records=records, executor=sanctions,
                            local_modes=local_modes,
                        ),
                        PortalStore(config.database_path, bot_id=group_id,
                                     site_url=config.site_url),
                        reviews.buttons, shortname=policy.shortname, records=records,
                        reviews=reviews, rules=ChatRules(config.database_path),
                        rating=rating,
                        warnings=Warnings(config.database_path, directory, executor=sanctions),
                        chat_settings=ChatSettings(config.database_path),
                        roster=Roster(config.database_path, directory),
                        reports=Reports(config.database_path, directory),
                        logs=LogRoutes(config.database_path, store, directory, peers=policy.peers),
                        branding=Branding(config.database_path, bot_id=group_id,
                                          owner_id=policy.branding_owner),
                        relief=Relief(config.database_path, directory),
                        history=history,
                        local_modes=local_modes,
                        manual_sanctions=ManualSanctions(
                            config.database_path, directory, sanctions,
                        ),
                        pins=PinState(config.database_path, store, client),
                    )
                workers = Workers(
                    store=store, inbox=inbox, operations=operations,
                    replies=ReplyQueue(config.database_path), client=client, policy=policy,
                    feed=FeedCapture(config.database_path, bot_id=group_id,
                                      peers=None if policy.self_service else policy.peers,
                                      publisher=publisher),
                    handler=handler, feed_actions=FeedActionConsumer(
                        config.database_path, bot_id=group_id,
                        peers=None if policy.self_service else policy.peers,
                        prepare=feed_effects.prepare,
                        enabled=lambda: not stop.is_set() and policy.commands and (
                            grants is not None or any(caps.feed_actions for caps in approved.values())
                        ),
                    ),
                    private_cases=private_cases,
                    exports=exports, upload_csv=upload_csv,
                    history=history,
                    rating=rating,
                    local_modes=local_modes,
                    sanctions=sanctions,
                    pending_deletes=pending_deletes,
                    media=media,
                )
                workers.feed_grants = grants
                if media is not None and policy.direct_messages:
                    workers.avatars = AvatarRefresh(
                        config.database_path, bot_id=group_id, client=client,
                        dm_allowed=workers._dm_allowed, download=media.download_avatar,
                    )
                if policy.peers or policy.self_service:
                    workers.feed_names = FeedNames(
                        config.database_path, bot_id=group_id,
                        peers=None if policy.self_service else policy.peers, client=client,
                    )
                async with LongPoll(client, inbox, lease) as poller:
                    await _supervise(workers, poller, lease, stop)
            finally:
                try:
                    if media is not None:
                        await media.close()
                finally:
                    await inbox.release(lease)
    finally:
        if publisher is not None:
            await publisher.close()
        await store.close()
    return 0
