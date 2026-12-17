"""Private message feed for the standalone SQLite deployment."""

import asyncio
import hmac
import json
import os
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.responses import JSONResponse, StreamingResponse

from app.services import portal
from app.services.feed_action_status import ACTIONS
from app.services.feed_delivery import TOKEN_ENV, TOKEN_HEADER, WEBHOOK_PATH
from app.services.feed_media import media_extension, safe_extension
from app.services.feed_policy import RETENTION_SECONDS
from app.services.feed_punishments import active_punishments
from app.utils.settings import load_local_config, local_value
from app.vk.config import ENV_FEED_WEBHOOK_SECRET, ENV_GROUP_ID
from app.vk.domain.feed_grants import ACTION_COLUMNS, LIVE_GRANTS, live_window, panel_actions
from web import db_api
from web.security import SESSION_COOKIE, origin_allowed

_PAGE = 100
_MAX_ID = 2**63 - 1
_MAX_JS_ID = 2**53 - 1
_WEBHOOK_MAX_BYTES = 1024
_WEBHOOK_MAX_PER_SECOND = 256
_FEED_REFRESH_INTERVAL = 1
_FEED_KEEPALIVE_INTERVAL = 15
# Display only: the VK worker still saves its own messages for future use.
_SHOW_VK_BOT_MESSAGES = False
_PRIVATE = {
    "Cache-Control": "private, no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}
_INLINE = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "video/mp4",
    "video/webm",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
}
_SELECT_ENTRIES = """SELECT f.edit_id, f.message_id, f.user_id, f.username, f.created_at, f.text,
    f.reply_to_message_id, f.reply_to_user_id, f.reply_to_username, f.message_url,
    f.has_media, f.is_content_label, f.media_type, f.via_bot_username,
    u.full_name, r.full_name AS reply_to_full_name
    FROM message_feed_list f
    LEFT JOIN seen_users u ON u.platform = f.platform AND u.chat_id = f.chat_id
                         AND u.user_id = f.user_id
    LEFT JOIN seen_users r ON r.platform = f.platform AND r.chat_id = f.chat_id
                         AND r.user_id = f.reply_to_user_id"""

_FEED_CHATS = """FROM chats c JOIN message_feed_groups g
    ON g.platform = c.platform AND g.chat_id = c.chat_id
    WHERE c.org_id = ? AND c.enabled = 1
    AND (c.platform = 'telegram' OR (c.peer_kind = 'conversation' AND c.bot_id > 0))"""

VkFeedGrants = Mapping[tuple[int, int, int], Collection[str]]  # (bot_id, chat_id, org_id)


def _vk_action_grants(grants: VkFeedGrants | None) -> dict[tuple[int, int, int], frozenset[str]]:
    # VK cannot unpin an exact CMID; a grant cannot override this limitation.
    return {
        scope: frozenset(actions) & (ACTIONS - {"unpin"})
        for scope, actions in (grants or {}).items()
    }


async def _live_vk_actions(
    conn: aiosqlite.Connection, org_id: int, *, chat_id: int | None = None,
) -> dict[tuple[int, int], frozenset[str]]:
    now = time.time()
    scope = " AND v.chat_id=?" if chat_id is not None else ""
    async with conn.execute(
        f"SELECT v.bot_id,v.chat_id,{ACTION_COLUMNS} {LIVE_GRANTS} AND v.org_id=?{scope}",
        (*live_window(now), org_id, *((chat_id,) if chat_id is not None else ())),
    ) as cursor:
        return {(row[0], row[1]): panel_actions(*row[2:]) for row in await cursor.fetchall()}


class FeedEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    platform: Literal["telegram", "vk"] = "telegram"
    bot_id: int | None = Field(default=None, gt=0, le=_MAX_ID)
    chat_id: int = Field(ge=-_MAX_ID, lt=0)
    org_id: int = Field(gt=0, le=_MAX_ID)
    message_id: int = Field(gt=0, le=_MAX_ID)
    edit_id: int = Field(ge=0, le=_MAX_ID)


@dataclass(frozen=True, slots=True)
class _FeedChat:
    org_id: int
    chat_id: int
    platform: str
    bot_id: int | None

    @property
    def key(self) -> tuple[int, str, int, int | None]:
        return (self.org_id, self.platform, self.chat_id, self.bot_id)

    @property
    def entry_scope(self) -> tuple[str, int, int]:
        return self.platform, self.chat_id, self.org_id

    @property
    def hidden_author(self) -> int | None:
        if not _SHOW_VK_BOT_MESSAGES and self.platform == "vk" and self.bot_id:
            return -self.bot_id
        return None


async def _authorize(conn: aiosqlite.Connection, request: Request) -> tuple[dict[str, Any], int]:
    session = await portal.resolve_session(
        conn, request.cookies.get(SESSION_COOKIE) or "", platform=None,
    )
    if session is None:
        raise HTTPException(401, "нужен вход на сайт", headers=_PRIVATE)
    org_id = session.get("active_org_id")
    if not org_id or portal.PERM_MODERATE not in await portal.member_permissions(
        conn, org_id, session["telegram_id"], platform=session["platform"],
    ):
        raise HTTPException(403, "недостаточно прав", headers=_PRIVATE)
    return session, int(org_id)


async def _find_chat(conn: aiosqlite.Connection, chat_id: int, org_id: int) -> _FeedChat | None:
    async with conn.execute(
        f"SELECT c.platform, c.bot_id {_FEED_CHATS} AND c.chat_id = ?", (org_id, chat_id),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return _FeedChat(org_id, chat_id, row["platform"], row["bot_id"])


async def _check_chat(conn: aiosqlite.Connection, chat_id: int, org_id: int) -> _FeedChat:
    chat = await _find_chat(conn, chat_id, org_id)
    if chat is None:
        raise HTTPException(404, "чат не найден", headers=_PRIVATE)
    return chat


async def _feed_punishments(
    conn: aiosqlite.Connection, chat: _FeedChat, users: Collection[int], *, now: int,
) -> dict[int, dict[str, dict[str, str | int | None]]]:
    if chat.platform == "telegram":
        return await active_punishments(conn, chat.chat_id, users, now=now)
    if not users:
        return {}
    marks = ",".join("?" for _ in users)
    async with conn.execute(
        f"""SELECT user_id, kind, id, until FROM punishments
            WHERE id IN (
                SELECT max(id) FROM punishments
                WHERE platform = ? AND chat_id = ? AND org_id = ? AND effect = 'emulated'
                  AND user_id IN ({marks}) AND kind IN ('mute', 'ban')
                GROUP BY user_id, kind
            ) AND revoked_at IS NULL AND (until IS NULL OR until > ?)""",
        (*chat.entry_scope, *users, now),
    ) as cur:
        result = {}
        for row in await cur.fetchall():
            result.setdefault(row["user_id"], {})[row["kind"]] = {
                "id": str(row["id"]), "until": row["until"], "effect": "emulated",
            }
        return result


async def _feed_items(conn, rows, chat: _FeedChat, now: int) -> list[dict]:
    punishments = await _feed_punishments(
        conn, chat, {row["user_id"] for row in rows if row["user_id"] is not None}, now=now,
    )
    names = {}
    if chat.platform == "vk":
        users = {row[field] for row in rows for field in ("user_id", "reply_to_user_id")
                 if row[field] is not None}
        if users:
            marks = ",".join("?" for _ in users)
            async with conn.execute(
                f"""SELECT user_id, full_name FROM vk_feed_names WHERE bot_id = ? AND org_id = ?
                    AND user_id IN ({marks}) AND checked_at > ? AND full_name IS NOT NULL""",
                (chat.bot_id, chat.org_id, *users, now - RETENTION_SECONDS),
            ) as cur:
                names = dict(await cur.fetchall())
    items = []
    for row in rows:
        item = dict(row)
        item["edited"] = bool(item["edit_id"])
        item["is_content_label"] = bool(item["is_content_label"])
        mime = item.pop("media_type")
        item["media_kind"] = mime.split("/", 1)[0] if mime in _INLINE else None
        item["chat_id"] = str(chat.chat_id)
        item["punishments"] = punishments.get(item["user_id"], {})
        for field, name_field in (
            ("user_id", "full_name"), ("reply_to_user_id", "reply_to_full_name"),
        ):
            if item[field] is not None:
                if item[field] in names:
                    item[name_field] = names[item[field]]
                item[field] = str(item[field])
        item["media_url"] = (
            f"/api/message-feed/chats/{chat.chat_id}/messages/{item['message_id']}/media"
            if item.pop("has_media") else None
        )
        if item["media_url"] and item["edited"]:
            item["media_url"] += f"?edit_id={item['edit_id']}"
        if chat.platform == "vk":
            item["platform"] = "vk"
            if chat.bot_id and item["user_id"] == str(-chat.bot_id):
                item["full_name"] = "Бот VK"
                item["is_own_bot"] = True
            if chat.bot_id and item["reply_to_user_id"] == str(-chat.bot_id):
                item["reply_to_full_name"] = "Бот VK"
            item["message_url"] = None  # The bot's VK peer is not the viewer's chat ID.
            if not item["edited"]:
                item["feed_url"] = db_api.vk_original_url(
                    chat.org_id, chat.chat_id, item["message_id"], item["created_at"],
                )
            for field in ("message_id", "reply_to_message_id", "edit_id"):
                if item[field] is not None and abs(item[field]) > _MAX_JS_ID:
                    item[field] = str(item[field])
        items.append(item)
    return items


def _media_range(value: str, size: int) -> tuple[int, int] | None:
    """Parse one byte range; ignore unsupported or malformed Range headers."""
    unit, _, bounds = value.partition("=")
    first, dash, last = bounds.partition("-")
    if unit.lower() != "bytes" or not dash or not (first or last):
        return None
    if any(
        not part.isascii() or not part.isdecimal() or len(part) > 19
        for part in (first, last) if part
    ):
        return None
    if not first:
        return max(0, size - int(last)), size - 1
    return int(first), min(int(last), size - 1) if last else size - 1


def message_feed_router(db_path: Path, *, vk_grants: VkFeedGrants | None = None) -> APIRouter:
    router = APIRouter(prefix="/api")
    grants = _vk_action_grants(vk_grants)
    tg_secret = os.getenv(TOKEN_ENV, "").strip().encode()
    module = load_local_config()
    vk_secret = local_value(module, os.environ, ENV_FEED_WEBHOOK_SECRET).encode()
    group = local_value(module, os.environ, ENV_GROUP_ID)
    vk_bot_id = int(group) if group.isascii() and group.isdecimal() and len(group) <= 19 else 0
    if tg_secret == vk_secret or not 0 < vk_bot_id <= _MAX_ID:
        # Don't allow VK to authenticate with the legacy Telegram credential.
        vk_secret = b""
    listeners: dict[tuple[int, str, int, int | None], set[asyncio.Queue[FeedEvent | None]]]
    listeners = defaultdict(set)
    rate: dict[str, tuple[int, int]] = {}

    async def authorized(request: Request) -> AsyncIterator[tuple[aiosqlite.Connection, int]]:
        try:
            async with db_api.open_db(db_path) as conn:
                # Session, permission and current chat ownership share one read snapshot.
                await conn.execute("BEGIN")
                _, org_id = await _authorize(conn, request)
                yield conn, org_id
        except aiosqlite.Error as exc:
            raise HTTPException(503, "лента пока недоступна", headers=_PRIVATE) from exc

    read_scope = asynccontextmanager(authorized)

    @router.post(WEBHOOK_PATH.removeprefix("/api"))
    async def ingest(request: Request):
        tokens = request.headers.getlist(TOKEN_HEADER)
        token = tokens[0].encode() if len(tokens) == 1 else b""
        if tg_secret and hmac.compare_digest(token, tg_secret):
            platform, bot_id = "telegram", None
        elif vk_secret and hmac.compare_digest(token, vk_secret):
            platform, bot_id = "vk", vk_bot_id
        else:
            raise HTTPException(403, "внутренний доступ запрещён", headers=_PRIVATE)

        # Bound work for the two authenticated publishers, before reading or parsing the body.
        second = int(time.monotonic())
        window, count = rate.get(platform, (second, 0))
        count = count if window == second else 0
        if count >= _WEBHOOK_MAX_PER_SECOND:
            raise HTTPException(429, "слишком много событий", headers=_PRIVATE)
        rate[platform] = (second, count + 1)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _WEBHOOK_MAX_BYTES:
                raise HTTPException(413, "событие слишком большое", headers=_PRIVATE)
            body.extend(chunk)
        try:
            event = FeedEvent.model_validate_json(body)
        except ValidationError as exc:
            raise HTTPException(422, "некорректное событие", headers=_PRIVATE) from exc
        if (event.platform, event.bot_id) != (platform, bot_id):
            raise HTTPException(403, "внутренний доступ запрещён", headers=_PRIVATE)

        empty = Response(status_code=204, headers=_PRIVATE)
        try:
            async with db_api.open_db(db_path) as conn:
                await conn.execute("BEGIN")
                chat = await _find_chat(conn, event.chat_id, event.org_id)
                if chat is None or chat.platform != platform or (
                    platform == "vk" and chat.bot_id != bot_id
                ):
                    return empty
                async with conn.execute(
                    """SELECT 1 FROM message_feed_list WHERE platform = ? AND chat_id = ?
                       AND org_id = ? AND message_id = ? AND edit_id = ? AND created_at > ?""",
                    (*chat.entry_scope, event.message_id, event.edit_id,
                     int(time.time()) - RETENTION_SECONDS),
                ) as cur:
                    if await cur.fetchone() is None:
                        return empty
        except aiosqlite.Error as exc:
            raise HTTPException(503, "лента пока недоступна", headers=_PRIVATE) from exc

        for queue in listeners.get(chat.key, ()):
            if queue.full():
                # Slow clients resync from SQLite rather than silently miss entries.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(event)
        return empty

    @router.get("/messages/stream")
    async def stream(request: Request, chat_id: Annotated[int, Query(ge=-_MAX_ID, lt=0)]):
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"} or (
            "origin" in request.headers
            and not origin_allowed(
                request.headers.get("origin"), None, allowed={str(request.base_url)},
            )
        ):
            raise HTTPException(403, "внешний доступ запрещён", headers=_PRIVATE)
        async with read_scope(request) as (conn, org_id):
            chat = await _check_chat(conn, chat_id, org_id)

        async def data_version(conn: aiosqlite.Connection) -> int:
            # PRAGMA data_version is only comparable on the same connection.
            async with conn.execute("PRAGMA data_version") as cur:
                return (await cur.fetchone())[0]

        async def events(version_conn: aiosqlite.Connection) -> AsyncIterator[str]:
            key = chat.key
            queue: asyncio.Queue[FeedEvent | None] = asyncio.Queue(maxsize=64)
            listeners[key].add(queue)
            try:
                version = await data_version(version_conn)
                yield "retry: 3000\nevent: ready\ndata: {}\n\n"
                loop = asyncio.get_running_loop()
                next_check = loop.time() + _FEED_REFRESH_INTERVAL
                next_keepalive = loop.time() + _FEED_KEEPALIVE_INTERVAL
                while True:
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=max(0, next_check - loop.time()),
                        )
                        if event is None:
                            return
                    except TimeoutError:
                        event = None
                    refresh = False
                    if loop.time() >= next_check:
                        current_version = await data_version(version_conn)
                        refresh = current_version != version
                        version = current_version
                        next_check = loop.time() + _FEED_REFRESH_INTERVAL
                    keepalive = loop.time() >= next_keepalive
                    if event is None and not refresh and not keepalive:
                        continue
                    items = []
                    try:
                        async with read_scope(request) as (conn, current_org):
                            if current_org != org_id:
                                raise HTTPException(403)
                            if await _check_chat(conn, chat_id, org_id) != chat:
                                raise HTTPException(404)
                            if event is not None:
                                now = int(time.time())
                                async with conn.execute(
                                    f"""{_SELECT_ENTRIES}
                                    WHERE f.platform = ? AND f.chat_id = ? AND f.org_id = ?
                                      AND f.message_id = ?
                                      AND f.edit_id = ? AND f.created_at > ?
                                      AND (? IS NULL OR f.user_id IS NOT ?)""",
                                    (*chat.entry_scope, event.message_id, event.edit_id,
                                      now - RETENTION_SECONDS, chat.hidden_author,
                                      chat.hidden_author),
                                ) as cur:
                                    rows = await cur.fetchall()
                                items = await _feed_items(conn, rows, chat, now)
                    except HTTPException as exc:
                        if exc.status_code in {401, 403, 404}:
                            yield "event: access-revoked\ndata: {}\n\n"
                        return
                    if items:
                        yield f"event: entry\ndata: {json.dumps(items[0])}\n\n"
                    if refresh:
                        yield "event: refresh\ndata: {}\n\n"
                    elif keepalive and not items:
                        yield ": keep-alive\n\n"
                    if keepalive:
                        next_keepalive = loop.time() + _FEED_KEEPALIVE_INTERVAL
            finally:
                listeners[key].discard(queue)
                if not listeners[key]:
                    del listeners[key]

        async def watch() -> AsyncIterator[str]:
            try:
                # No long-lived transaction: writers can commit and WAL can checkpoint.
                async with db_api.open_db(db_path) as conn:
                    async with aclosing(events(conn)) as stream_events:
                        async for chunk in stream_events:
                            yield chunk
            except aiosqlite.Error:
                return  # EventSource reconnects and loads the latest page on ready.

        return StreamingResponse(
            watch(), media_type="text/event-stream",
            headers={**_PRIVATE, "X-Accel-Buffering": "no"},
        )

    @router.get("/message-feed/chats")
    async def chats(scope: Annotated[tuple[aiosqlite.Connection, int], Depends(authorized)]):
        conn, org_id = scope
        async with conn.execute(
            f"SELECT c.chat_id, c.title, c.platform, c.bot_id {_FEED_CHATS} "
            "ORDER BY c.title, c.chat_id",
            (org_id,),
        ) as cur:
            rows = await cur.fetchall()
        items = []
        live = await _live_vk_actions(conn, org_id) if any(row["platform"] == "vk" for row in rows) else {}
        for row in rows:
            chat_id = str(row["chat_id"])
            item = {"chat_id": chat_id, "title": row["title"] or chat_id}
            if row["platform"] == "vk":
                key = row["bot_id"], row["chat_id"]
                actions = grants.get((*key, org_id), frozenset()) | live.get(key, frozenset())
                item.update(platform="vk", capabilities={"actions": sorted(actions)})
            items.append(item)
        return JSONResponse(
            {"items": items},
            headers=_PRIVATE,
        )

    @router.get("/message-feed/chats/{chat_id}/messages")
    async def messages(
        chat_id: int,
        scope: Annotated[tuple[aiosqlite.Connection, int], Depends(authorized)],
        before: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
        before_at: Annotated[int | None, Query(ge=0, le=_MAX_ID)] = None,
        before_edit: Annotated[int, Query(ge=0, le=_MAX_ID)] = 0,
        bucket_start: Annotated[int | None, Query(ge=0, le=_MAX_ID)] = None,
        bucket_end: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
        original_id: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
        original_at: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
        original_org: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
        limit: Annotated[int, Query(ge=1, le=_PAGE)] = _PAGE,
    ):
        conn, org_id = scope
        if not -_MAX_ID <= chat_id < 0:
            raise HTTPException(404, "чат не найден", headers=_PRIVATE)
        chat = await _check_chat(conn, chat_id, org_id)
        if any(value is not None for value in (original_id, original_at, original_org)):
            if (original_id is None or original_at is None or original_org is None
                    or before is not None or before_at is not None or before_edit
                    or bucket_start is not None or bucket_end is not None):
                raise HTTPException(
                    422, "нужны организация, ID и время оригинала VK", headers=_PRIVATE,
                )
            if original_org != org_id or chat.platform != "vk":
                raise HTTPException(404, "оригинал не найден", headers=_PRIVATE)
            now = int(time.time())
            async with conn.execute(
                f"""{_SELECT_ENTRIES}
                    WHERE f.platform = ? AND f.chat_id = ? AND f.org_id = ?
                      AND f.message_id = ? AND f.created_at = ? AND f.edit_id = 0
                       AND f.created_at > ? AND (? IS NULL OR f.user_id IS NOT ?)""",
                 (*chat.entry_scope, original_id, original_at, now - RETENTION_SECONDS,
                  chat.hidden_author, chat.hidden_author),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                raise HTTPException(404, "оригинал не найден", headers=_PRIVATE)
            return JSONResponse({
                "items": await _feed_items(conn, rows, chat, now), "next_before": None,
                "next_before_at": None, "next_before_edit": None,
            }, headers=_PRIVATE)
        if (bucket_start is None) != (bucket_end is None) or (
            bucket_start is not None and bucket_end is not None and bucket_start >= bucket_end
        ):
            raise HTTPException(422, "нужен корректный интервал [начало, конец)", headers=_PRIVATE)
        now = int(time.time())
        lower = max(now - RETENTION_SECONDS + 1, bucket_start or 0)
        upper = bucket_end if bucket_end is not None else _MAX_ID
        interval = (*chat.entry_scope, lower, upper, chat.hidden_author, chat.hidden_author)
        # Match the dashboard's moderation-event window, not the feed TTL window.
        # EXISTS keeps a feed entry unique even if the message was checked twice.
        checked = ""
        checked_params = ()
        if bucket_start is not None:
            checked = """AND EXISTS (
                SELECT 1 FROM events e
                WHERE e.platform = f.platform AND e.chat_id = f.chat_id
                  AND e.message_id = f.message_id
                  AND (e.platform = 'telegram' OR (e.org_id = f.org_id AND e.bot_id = ?))
                  AND e.created_at >= ? AND e.created_at < ?
                  AND e.verdict IN ('allow', 'review', 'block')
            )"""
            checked_params = (chat.bot_id, bucket_start, bucket_end)
        total = None
        if bucket_start is not None and before is None and before_at is None:
            async with conn.execute(
                f"""SELECT count(*) FROM message_feed_list f
                    WHERE f.platform = ? AND f.chat_id = ? AND f.org_id = ?
                       AND f.created_at >= ? AND f.created_at < ?
                       AND (? IS NULL OR f.user_id IS NOT ?)
                    {checked}""",
                (*interval, *checked_params),
            ) as cur:
                total = (await cur.fetchone())[0]
        async with conn.execute(
            f"""{_SELECT_ENTRIES}
                WHERE f.platform = ? AND f.chat_id = ? AND f.org_id = ?
                   AND f.created_at >= ? AND f.created_at < ?
                   AND (? IS NULL OR f.user_id IS NOT ?)
                  {checked}
                 AND (? IS NULL OR f.message_id < ?)
                 AND (f.created_at, f.message_id, f.edit_id) < (?, ?, ?)
               ORDER BY f.created_at DESC, f.message_id DESC, f.edit_id DESC LIMIT ?""",
            (
                *interval,
                *checked_params,
                before if before_at is None else None,
                before,
                before_at if before_at is not None else _MAX_ID,
                before if before is not None else _MAX_ID,
                before_edit,
                limit + 1,
            ),
        ) as cur:
            rows = await cur.fetchall()
        items = await _feed_items(conn, rows[:limit], chat, now)
        return JSONResponse(
            {
                "items": items,
                "next_before": items[-1]["message_id"] if len(rows) > limit else None,
                "next_before_at": items[-1]["created_at"] if len(rows) > limit else None,
                "next_before_edit": items[-1]["edit_id"] if len(rows) > limit else None,
                **({"total": total} if total is not None else {}),
            },
            headers=_PRIVATE,
        )

    @router.get("/message-feed/chats/{chat_id}/messages/{message_id}/media")
    async def media(
        chat_id: int,
        message_id: int,
        request: Request,
        scope: Annotated[tuple[aiosqlite.Connection, int], Depends(authorized)],
        edit_id: Annotated[int, Query(ge=0, le=_MAX_ID)] = 0,
    ):
        conn, org_id = scope
        if not (-_MAX_ID <= chat_id < 0 and 0 < message_id <= _MAX_ID):
            raise HTTPException(404, "файл не найден", headers=_PRIVATE)
        chat = await _find_chat(conn, chat_id, org_id)
        if chat is None:
            raise HTTPException(404, "файл не найден", headers=_PRIVATE)
        async with conn.execute(
            """SELECT f.media, f.media_type, f.media_extension FROM message_feed_entries f
               WHERE f.platform = ? AND f.chat_id = ? AND f.org_id = ? AND f.message_id = ?
                  AND f.created_at > ? AND f.media IS NOT NULL AND f.edit_id = ?
                  AND (? IS NULL OR f.user_id IS NOT ?)""",
             (*chat.entry_scope, message_id, int(time.time()) - RETENTION_SECONDS, edit_id,
              chat.hidden_author, chat.hidden_author),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(404, "файл не найден", headers=_PRIVATE)
        mime = row["media_type"]
        headers = {**_PRIVATE, "Content-Security-Policy": "default-src 'none'; sandbox"}
        disposition = "inline"
        extension = media_extension(mime)
        if mime not in _INLINE:
            mime = "application/octet-stream"
            disposition = "attachment"
            extension = safe_extension(row["media_extension"]) or extension
        headers["Content-Disposition"] = (
            f'{disposition}; filename="{chat.platform}-{message_id}.{extension or "bin"}"'
        )
        data = row["media"]
        if mime in _INLINE:
            headers["Accept-Ranges"] = "bytes"
            bounds = (
                None if "if-range" in request.headers
                else _media_range(request.headers.get("range", ""), len(data))
            )
            if bounds is not None:
                start, end = bounds
                if start > end:
                    headers["Content-Range"] = f"bytes */{len(data)}"
                    return Response(status_code=416, headers=headers)
                headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                return Response(
                    data[start:end + 1], status_code=206, media_type=mime, headers=headers,
                )
        return Response(data, media_type=mime, headers=headers)

    return router
