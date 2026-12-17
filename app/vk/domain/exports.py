"""Bounded, scoped moderation CSV for an explicitly enabled private VK upload."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

import aiohttp
from yarl import URL

from app.commands import Access
from app.db.contract.models import Event
from app.db.vk_storage.ingress import InboxClaim, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.queue import EXPORT_MAX, build_csv, export_row
from app.vk.domain.commands import EXPORT_ROW_LIMIT, ExportArgs
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import Directory, is_human
from app.vk.transport.errors import VkError

MAX_CSV_BYTES = 2 * 1024 * 1024
CSV_TITLE = "shield-moderation.csv"
_MAX_UPLOAD_RESPONSE = 8192
_FILE_KEY = re.compile(r"[ -~]{1,4096}")
_ACCESS_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_UPLOAD_HOST = re.compile(r"(?:[a-z0-9-]+\.)+(?:vk\.com|vk\.ru|userapi\.com)")
EXPORT_UNAVAILABLE = "Экспорт доступен только в разрешённые личные сообщения VK."


def valid_upload_host(host: str) -> bool:
    return len(host) <= 253 and _UPLOAD_HOST.fullmatch(host) is not None


@dataclass(frozen=True, slots=True)
class ExportDelivery:
    source: ChatRef
    org_id: int
    args: ExportArgs


@dataclass(frozen=True, slots=True)
class ExportDocument:
    body: bytes = field(repr=False)
    truncated: bool = False
    rows: int = 0


class Exports(_SQLiteStore):
    def __init__(
        self, path: str | Path, directory: Directory, *, clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        self._directory = directory

    async def authorize(self, claim: InboxClaim, delivery: ExportDelivery) -> bool:
        chat = delivery.source
        actor_id = claim.event.native_author_id
        if (not _check_message(claim, chat) or not is_human(actor_id)
                or claim.received_at + REPLY_TTL <= self._clock()):
            return False
        if await self._directory.conversation_access(chat, UserRef("vk", actor_id)) != Access.ADMIN:
            return False
        return await self._run(
            lambda conn, now: self._current(conn, now, claim, delivery), write=False,
        )

    @staticmethod
    def _current(conn, now, claim: InboxClaim, delivery: ExportDelivery) -> bool:
        row = _chat(conn, delivery.source)
        return (row is not None and row["org_id"] == delivery.org_id
                and now < claim.received_at + REPLY_TTL)

    async def consume(self, claim: InboxClaim, delivery: ExportDelivery) -> ExportDocument | None:
        if not await self.authorize(claim, delivery):
            return None
        args = delivery.args
        if not 0 < args.seconds <= EXPORT_MAX or not 1 <= args.row_limit <= EXPORT_ROW_LIMIT:
            return None

        def claim_export(conn: sqlite3.Connection, now: float) -> int | None:
            if not self._current(conn, now, claim, delivery):
                return None
            if not ReplyQueue.complete_in_transaction(conn, now, claim, ()):
                return None
            return int(now)

        stamp = await self._run(claim_export)
        if stamp is None:
            return None

        def read(conn: sqlite3.Connection, now: float) -> ExportDocument | None:
            chat = delivery.source
            # One statement ties the historical snapshot to the current chat membership.
            rows = conn.execute(
                "SELECT e.id, e.chat_id, e.message_id, e.user_id, e.verdict, e.score, "
                "e.findings_json, e.action, e.rule_id, e.created_at "
                "FROM events e JOIN chats c ON c.chat_id=e.chat_id AND c.platform=e.platform "
                "AND c.bot_id=e.bot_id AND c.org_id=e.org_id "
                "WHERE e.platform='vk' AND e.chat_id=? AND e.bot_id=? AND e.org_id=? "
                "AND c.native_peer_id=? AND c.peer_kind='conversation' AND c.enabled=1 "
                "AND e.created_at BETWEEN ? AND ? ORDER BY e.created_at DESC, e.id DESC LIMIT ?",
                (chat.chat_id, chat.bot_id, delivery.org_id, chat.native_peer_id,
                 stamp - args.seconds, stamp, args.row_limit + 1),
            ).fetchall()
            if not self._current(conn, now, claim, delivery):
                return None
            if not rows:
                return ExportDocument(b"")
            data = tuple(export_row(Event.from_row(row)) for row in rows[:args.row_limit])
            body = build_csv(data)
            if len(body) > MAX_CSV_BYTES:
                return None
            return ExportDocument(body, len(rows) > args.row_limit, len(data))

        return await self._run(read, write=False)


class CsvUpload:
    """Single HTTPS multipart hop to the operator-verified VK upload host."""

    def __init__(self, http: aiohttp.ClientSession, host: str) -> None:
        if not valid_upload_host(host):
            raise ValueError("Invalid VK CSV upload host")
        self._http = http
        self._host = host

    async def __call__(self, endpoint: object, body: bytes) -> str:
        if (not isinstance(endpoint, str) or not 1 <= len(endpoint) <= 4096
                or not endpoint.isascii() or any(not 33 <= ord(c) <= 126 for c in endpoint)
                or "\\" in endpoint or "#" in endpoint or not 0 < len(body) <= MAX_CSV_BYTES):
            raise VkError("Invalid VK CSV upload request")
        try:
            url = URL(endpoint)
            if (url.scheme != "https" or url.raw_host != self._host or url.port != 443
                    or url.raw_user is not None or url.raw_password is not None):
                raise ValueError
        except ValueError:
            raise VkError("Unverified VK CSV upload endpoint") from None

        data = aiohttp.FormData()
        data.add_field("file", body, filename=CSV_TITLE, content_type="text/csv")
        try:
            async with self._http.post(
                url, data=data, allow_redirects=False, auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                if response.status != 200 or response.content_type != "application/json":
                    raise ValueError
                raw = bytearray()
                async for part in response.content.iter_chunked(2048):
                    raw.extend(part)
                    if len(raw) > _MAX_UPLOAD_RESPONSE:
                        raise ValueError
                result = json.loads(raw)
                if isinstance(result, dict) and "error" not in result:
                    key = result.get("file")
                    if upload_file_key(key):
                        return key
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            pass
        raise VkError("VK CSV upload not confirmed")


def attachment(result: object) -> str | None:
    if not isinstance(result, dict) or result.get("type") != "doc":
        return None
    doc = result.get("doc")
    if not isinstance(doc, dict):
        return None
    owner, doc_id, key = doc.get("owner_id"), doc.get("id"), doc.get("access_key")
    if (type(owner) is not int or not 0 < abs(owner) < 2**52 or type(doc_id) is not int
            or not 0 < doc_id < 2**52):
        return None
    if key is not None and (not isinstance(key, str) or not _ACCESS_KEY.fullmatch(key)):
        return None
    return f"doc{owner}_{doc_id}" + (f"_{key}" if key else "")


def upload_file_key(key: object) -> TypeGuard[str]:
    return isinstance(key, str) and _FILE_KEY.fullmatch(key) is not None
