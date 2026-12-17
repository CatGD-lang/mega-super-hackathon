"""Best-effort enrichment of a captured VK feed original with one verified photo."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from yarl import URL

from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.scoped import ChatRef
from app.services.feed import MAX_MEDIA_BYTES
from app.services.feed_policy import RETENTION_SECONDS
from app.services.profile_avatar import MAX_AVATAR_BYTES
from app.vk.domain.feed import FeedNotice, Publisher
from app.vk.domain.membership import matches_event
from app.vk.transport.client import VkClient
from app.vk.transport.events import CHAT_BASE, MAX_ATTACHMENTS, IncomingMessage

_LOG = logging.getLogger(__name__)
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9]{0,62}")
_V4_SPECIAL = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "192.88.99.0/24")))
_V6_GLOBAL = ipaddress.ip_network("2000::/3")
_V6_SPECIAL = tuple(map(ipaddress.ip_network, ("2001::/23", "2002::/16", "3fff::/20")))
_IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png"}


def valid_cdn_host(host: object) -> bool:
    """Check hostname syntax only; the operator must verify the CDN contract."""
    return isinstance(host, str) and len(host) <= 253 and _HOST.fullmatch(host.lower()) is not None


def _positive_id(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _exact(value: object, expected: int) -> bool:
    return type(value) is int and value == expected


def _cdn_url(raw: object, hosts: frozenset[str]) -> URL | None:
    if (
        not isinstance(raw, str) or not 1 <= len(raw) <= 4096
        or not raw.startswith("https://") or re.search(r"[^!-~]|[\\#]", raw)
    ):
        return None
    authority, separator, _ = raw[8:].partition("/")
    if not separator or authority.lower().removesuffix(":443") not in hosts:
        return None
    try:
        url = URL(raw, encoded=True)
        if (url.raw_host is None or url.raw_host.lower() not in hosts or url.port != 443
                or url.raw_user is not None or url.raw_password is not None):
            return None
    except ValueError:
        return None
    return None if any(key.lower() == "access_token" for key in url.query) else url


def _public_address(value: str, family: int) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return family == socket.AF_INET and not any(address in net for net in _V4_SPECIAL)
    return (
        family == socket.AF_INET6 and address.scope_id is None and address in _V6_GLOBAL
        and not any(address in net for net in _V6_SPECIAL)
    )


class _PublicResolver(AbstractResolver):
    """The connector gets only the checked numeric sockaddrs, not a second DNS lookup."""

    def __init__(self, hosts: frozenset[str], limit: int) -> None:
        self._hosts = hosts
        self._limit = limit
        self._pending: set[asyncio.Task] = set()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[
        ResolveResult
    ]:
        if host.lower() not in self._hosts or port != 443 or len(self._pending) >= self._limit:
            raise OSError("VK CDN resolution refused")
        # Absolute DNS name avoids a system search suffix. getaddrinfo may still be
        # running in an OS thread after a request timeout; keep that slot reserved.
        task = asyncio.create_task(asyncio.get_running_loop().getaddrinfo(
            host + ".", port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        ))
        self._pending.add(task)
        task.add_done_callback(self._done)
        answers = await asyncio.shield(task)
        if not 1 <= len(answers) <= 32:
            raise OSError("VK CDN DNS answer refused")
        results: list[ResolveResult] = []
        for af, _, _, _, sockaddr in answers:
            ip = sockaddr[0]
            if (not _public_address(ip, af) or sockaddr[1] != port
                    or (af == socket.AF_INET6 and sockaddr[3] != 0)):
                raise OSError("VK CDN DNS answer refused")
            if family in (socket.AF_UNSPEC, af):
                results.append({
                    "hostname": host, "host": ip, "port": port, "family": af,
                    "proto": socket.IPPROTO_TCP, "flags": socket.AI_NUMERICHOST,
                })
        if not results:
            raise OSError("VK CDN has no usable address")
        return results

    def _done(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        if not task.cancelled():
            task.exception()

    async def close(self) -> None:
        # Requests do not own the resolver. OS DNS calls are tracked until completion.
        pass


@dataclass(frozen=True, slots=True)
class _Original:
    notice: FeedNotice
    peer: int
    author: int
    created_at: int
    native_message: int | None
    photos: frozenset[tuple[int, int]]


def _photo_url(payload: object, job: _Original, hosts: frozenset[str]) -> URL | None:
    if not isinstance(payload, dict) or "error" in payload or not _exact(payload.get("count"), 1):
        return None
    items = payload.get("items")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    row = items[0]
    if (
        "action" in row or "error" in row or not _exact(row.get("peer_id"), job.peer)
        or not _exact(row.get("conversation_message_id"), job.notice.message_id)
        or not _exact(row.get("from_id"), job.author)
        or not _exact(row.get("date"), job.created_at)
        or (job.native_message is not None and not _exact(row.get("id"), job.native_message))
    ):
        return None
    attachments = row.get("attachments")
    if not isinstance(attachments, list) or not 1 <= len(attachments) <= MAX_ATTACHMENTS:
        return None
    for attachment in attachments:
        if not isinstance(attachment, dict) or attachment.get("type") != "photo":
            continue
        photo = attachment.get("photo")
        if not isinstance(photo, dict):
            continue
        owner, photo_id = photo.get("owner_id"), photo.get("id")
        if (type(owner) is not int or type(photo_id) is not int
                or (owner, photo_id) not in job.photos):
            continue
        sizes = photo.get("sizes")
        if not isinstance(sizes, list) or not 1 <= len(sizes) <= 32:
            continue
        best_url, best_area = None, 0
        for size in sizes:
            if not isinstance(size, dict):
                continue
            width, height = size.get("width"), size.get("height")
            if not (_positive_id(width) and _positive_id(height)):
                continue
            if width <= 4096 and height <= 4096 and width * height > best_area:
                url = _cdn_url(size.get("url"), hosts)
                if url is not None:
                    best_url, best_area = url, width * height
        if best_url is not None:
            return best_url
    return None


def _signature(body: bytearray, mime: str) -> bool:
    if mime == "image/jpeg":
        return len(body) > 5 and body.startswith(b"\xff\xd8\xff") and body.endswith(b"\xff\xd9")
    return (
        mime == "image/png" and len(body) >= 45
        and body.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        and body.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")
    )


class MediaWorker(_SQLiteStore):
    """One worker per VK client/bot/event loop. Only schedule after a new capture.

    ``cdn_hosts`` are operator-verified exact hostnames, empty by default. The
    provider client carries the bot token; the isolated CDN session never does.
    ``schedule`` returns admission, not success; overload leaves metadata intact.
    ``close`` stops admission, drops queued jobs and drains bounded in-flight work.
    The caller owns the provider client and publisher, and closes them afterward.
    """

    def __init__(
        self, path: str | Path, client: VkClient, *, bot_id: int, peers: frozenset[int] | None,
        cdn_hosts: frozenset[str] = frozenset(), publisher: Publisher | None = None,
        concurrency: int = 2, max_pending: int = 16, max_bytes: int = MAX_MEDIA_BYTES,
        timeout: float = 10.0, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=1000)
        if (
            not _positive_id(bot_id) or any(not _positive_id(p) or p <= CHAT_BASE for p in (peers or ()))
            or type(concurrency) is not int or not 1 <= concurrency <= 4
            or type(max_pending) is not int or not concurrency <= max_pending <= 32
            or type(max_bytes) is not int or not 1 <= max_bytes <= MAX_MEDIA_BYTES
            or type(timeout) not in (int, float) or not 0 < timeout <= 20
        ):
            raise ValueError("Invalid VK media worker configuration")
        if any(not valid_cdn_host(host) for host in cdn_hosts):
            raise ValueError("Invalid verified VK CDN hostname")
        self._bot_id = bot_id
        self._peers = None if peers is None else frozenset(peers)
        self._hosts = frozenset(host.lower() for host in cdn_hosts)
        self._client = client
        self._publisher = publisher
        self._resolver = _PublicResolver(self._hosts, concurrency)
        self._slots = asyncio.Semaphore(concurrency)
        self._limit = max_pending
        self._max_bytes = max_bytes
        self._network_timeout = timeout
        self._pending: dict[FeedNotice, asyncio.Task] = {}
        self._closed = False

    def schedule(self, chat: ChatRef, claim: InboxClaim, notice: FeedNotice) -> bool:
        event = claim.event
        if (
            not self._hosts or self._closed or len(self._pending) >= self._limit
            or type(event) is not IncomingMessage or not matches_event(event, chat, self._bot_id)
            or not _exact(claim.group_id, self._bot_id) or chat.peer_kind != "conversation"
            or not _exact(claim.peer_id, event.native_peer_id)
            or self._peers is not None and claim.peer_id not in self._peers
            or not _positive_id(notice.org_id) or notice.chat_id != chat.chat_id
            or not _positive_id(event.cmid) or not _exact(notice.message_id, event.cmid)
            or not _positive_id(event.native_author_id) or not _positive_id(event.occurred_at)
            or (event.global_id is not None and not _positive_id(event.global_id))
            or notice in self._pending
        ):
            return False
        photos = frozenset(
            (ref.owner_id, ref.object_id) for ref in event.media_refs[:MAX_ATTACHMENTS]
            if ref.kind == "photo" and type(ref.owner_id) is int and 0 < abs(ref.owner_id) < 2**63
            and _positive_id(ref.object_id)
        )
        if not photos:
            return False
        job = _Original(notice, claim.peer_id, event.native_author_id, event.occurred_at,
                        event.global_id, photos)
        deadline = asyncio.get_running_loop().time() + self._network_timeout
        self._pending[notice] = asyncio.create_task(self._run_job(job, deadline))
        return True

    async def wait_idle(self) -> None:
        while self._pending:
            await asyncio.wait(tuple(self._pending.values()))

    async def close(self) -> None:
        self._closed = True
        await self.wait_idle()

    def _current(self, conn: sqlite3.Connection, now: float, job: _Original) -> int | None:
        if not now - RETENTION_SECONDS < job.created_at <= now + 60:
            return None
        row = conn.execute(
            """SELECT f.rowid FROM message_feed f
                JOIN chats c USING (platform, chat_id)
                JOIN message_feed_groups g USING (platform, chat_id)
                JOIN portal_orgs o ON o.id = c.org_id
                WHERE f.platform = 'vk' AND f.chat_id = ? AND f.message_id = ?
                  AND f.org_id = ? AND c.org_id = f.org_id AND c.bot_id = ?
                  AND c.native_peer_id = ? AND c.peer_kind = 'conversation' AND c.enabled = 1
                  AND f.user_id = ? AND f.created_at = ? AND f.native_message_id IS ?
                  AND f.media IS NULL""",
            (job.notice.chat_id, job.notice.message_id, job.notice.org_id, self._bot_id,
             job.peer, job.author, job.created_at, job.native_message),
        ).fetchone()
        return None if row is None else row[0]

    async def _fetch(self, job: _Original, rowid: int) -> tuple[bytearray, str] | None:
        payload = await self._client.call("messages.getByConversationMessageId", {
            "peer_id": job.peer, "conversation_message_ids": [job.notice.message_id],
        })
        url = _photo_url(payload, job, self._hosts)
        if url is None or rowid != await self._run(
            lambda conn, now: self._current(conn, now, job), write=False,
        ):
            return None
        return await self._download(url)

    async def _download(self, url: URL) -> tuple[bytearray, str] | None:
        return await self._download_image(url, self._max_bytes)

    async def download_avatar(self, raw_url: str) -> tuple[str, bytes] | None:
        """Use the same exact host policy, resolver and network budget as feed photos."""
        if self._closed:
            return None
        url = _cdn_url(raw_url, self._hosts)
        if url is None:
            return None
        async with self._slots:
            if self._closed:
                return None
            image = await self._download_image(url, min(self._max_bytes, MAX_AVATAR_BYTES))
        if image is None or image[1] != "image/jpeg":
            return None
        return image[1], bytes(image[0])

    async def _download_image(self, url: URL, max_bytes: int) -> tuple[bytearray, str] | None:
        # No proxy/env credentials, cookies, shared connection or shared API session.
        connector = aiohttp.TCPConnector(
            resolver=self._resolver, use_dns_cache=False, force_close=True, limit=1, ssl=True,
        )
        async with aiohttp.ClientSession(
            connector=connector, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False, timeout=aiohttp.ClientTimeout(total=self._network_timeout),
        ) as session, session.get(
            url, allow_redirects=False, headers={"Accept-Encoding": "identity"},
        ) as response:
            mime = response.headers.get("Content-Type", "").lower()
            encodings = response.headers.getall("Content-Encoding", ())
            length = response.content_length
            if (
                response.status != 200 or mime not in _IMAGE_TYPES
                or len(response.headers.getall("Content-Type", ())) != 1
                or (encodings and tuple(encodings) != ("identity",))
                or length is not None and not 0 < length <= max_bytes
            ):
                return None
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                if len(body) + len(chunk) > max_bytes:
                    return None
                body.extend(chunk)
            if (length is not None and len(body) != length) or not _signature(body, mime):
                return None
            return body, mime

    async def _run_job(self, job: _Original, deadline: float) -> None:
        loop = asyncio.get_running_loop()
        try:
            async with self._slots:
                if self._closed or loop.time() >= deadline:
                    return
                rowid = await self._run(
                    lambda conn, now: self._current(conn, now, job), write=False,
                )
                if rowid is None or loop.time() >= deadline:
                    return
                image = await asyncio.wait_for(self._fetch(job, rowid), deadline - loop.time())
                if image is None:
                    return
                body, mime = image

                def attach(conn: sqlite3.Connection, now: float) -> bool:
                    # BEGIN IMMEDIATE: the scope and original are checked under the write lock.
                    if rowid != self._current(conn, now, job):
                        return False
                    return conn.execute(
                        "UPDATE message_feed SET media = ?, media_type = ?, media_extension = ? "
                        "WHERE platform = 'vk' AND rowid = ?",
                        (body, mime, _IMAGE_TYPES[mime], rowid),
                    ).rowcount == 1

                if await self._run(attach) and self._publisher is not None:
                    n = job.notice
                    self._publisher.publish(n.chat_id, n.org_id, n.message_id, 0)
        except Exception:
            # HTTP errors can contain signed CDN URLs; never log exception details.
            _LOG.debug("VK media enrichment failed")
        finally:
            self._pending.pop(job.notice, None)
