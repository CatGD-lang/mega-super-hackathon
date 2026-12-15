"""Private message feed for the standalone SQLite deployment."""

import asyncio
import hmac
import json
import os
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from typing import Annotated

import aiosqlite
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse, StreamingResponse

from app.services import portal
from app.services.feed_delivery import TOKEN_ENV, TOKEN_HEADER, WEBHOOK_PATH
from app.services.feed_media import media_extension, safe_extension
from app.services.feed_policy import RETENTION_SECONDS
from app.services.feed_punishments import active_punishments
from web import db_api
from web.security import SESSION_COOKIE

_PAGE = 100
_MAX_ID = 2**63 - 1
_FEED_REFRESH_INTERVAL = 1
_FEED_KEEPALIVE_INTERVAL = 15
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
    LEFT JOIN seen_users u ON u.chat_id = f.chat_id AND u.user_id = f.user_id
    LEFT JOIN seen_users r ON r.chat_id = f.chat_id AND r.user_id = f.reply_to_user_id"""


class FeedEvent(BaseModel):
    chat_id: int = Field(ge=-_MAX_ID, lt=0)
    org_id: int = Field(gt=0, le=_MAX_ID)
    message_id: int = Field(gt=0, le=_MAX_ID)
    edit_id: int = Field(ge=0, le=_MAX_ID)


async def _check_chat(conn: aiosqlite.Connection, chat_id: int, org_id: int) -> None:
    async with conn.execute(
        """SELECT 1 FROM chats c JOIN message_feed_groups g ON g.chat_id = c.chat_id
           WHERE c.chat_id = ? AND c.org_id = ? AND c.enabled = 1""",
        (chat_id, org_id),
    ) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(404, "чат не найден", headers=_PRIVATE)


async def _feed_items(conn, rows, chat_id: int, now: int) -> list[dict]:
    punishments = await active_punishments(
        conn, chat_id, {row["user_id"] for row in rows if row["user_id"] is not None}, now=now,
    )
    items = []
    for row in rows:
        item = dict(row)
        item["edited"] = bool(item["edit_id"])
        item["is_content_label"] = bool(item["is_content_label"])
        mime = item.pop("media_type")
        item["media_kind"] = mime.split("/", 1)[0] if mime in _INLINE else None
        item["chat_id"] = str(chat_id)
        item["punishments"] = punishments.get(item["user_id"], {})
        for field in ("user_id", "reply_to_user_id"):
            if item[field] is not None:
                item[field] = str(item[field])
        item["media_url"] = (
            f"/api/message-feed/chats/{chat_id}/messages/{item['message_id']}/media"
            if item.pop("has_media") else None
        )
        if item["media_url"] and item["edited"]:
            item["media_url"] += f"?edit_id={item['edit_id']}"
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


def message_feed_router(db_path: Path) -> APIRouter:
    router = APIRouter(prefix="/api")
    secret = os.getenv(TOKEN_ENV, "").strip()
    listeners: dict[tuple[int, int], set[asyncio.Queue[FeedEvent | None]]] = defaultdict(set)

    async def authorized(request: Request) -> AsyncIterator[tuple[aiosqlite.Connection, int]]:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            raise HTTPException(401, "нужен вход на сайт", headers=_PRIVATE)
        try:
            async with db_api.open_db(db_path) as conn:
                # Session, permission and current chat ownership share one read snapshot.
                await conn.execute("BEGIN")
                session = await portal.resolve_session(conn, token)
                if session is None:
                    raise HTTPException(401, "нужен вход на сайт", headers=_PRIVATE)
                org_id = session.get("active_org_id")
                if not org_id or portal.PERM_MODERATE not in await portal.member_permissions(
                    conn, org_id, session["telegram_id"]
                ):
                    raise HTTPException(403, "недостаточно прав", headers=_PRIVATE)
                yield conn, int(org_id)
        except aiosqlite.Error as exc:
            raise HTTPException(503, "лента пока недоступна", headers=_PRIVATE) from exc

    read_scope = asynccontextmanager(authorized)

    async def verify_webhook(
        token: Annotated[str, Header(alias=TOKEN_HEADER)] = "",
    ) -> None:
        if not secret or not hmac.compare_digest(token.encode(), secret.encode()):
            raise HTTPException(403, "внутренний доступ запрещён", headers=_PRIVATE)

    @router.post(WEBHOOK_PATH.removeprefix("/api"), dependencies=[Depends(verify_webhook)])
    async def ingest(event: FeedEvent):
        for queue in listeners.get((event.org_id, event.chat_id), ()):
            if queue.full():
                # Slow clients resync from SQLite rather than silently miss entries.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait(event)
        return Response(status_code=204, headers=_PRIVATE)

    @router.get("/messages/stream")
    async def stream(request: Request, chat_id: Annotated[int, Query(ge=-_MAX_ID, lt=0)]):
        async with read_scope(request) as (conn, org_id):
            await _check_chat(conn, chat_id, org_id)

        async def data_version(conn: aiosqlite.Connection) -> int:
            # PRAGMA data_version is only comparable on the same connection.
            async with conn.execute("PRAGMA data_version") as cur:
                return (await cur.fetchone())[0]

        async def events(version_conn: aiosqlite.Connection) -> AsyncIterator[str]:
            key = (org_id, chat_id)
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
                            await _check_chat(conn, chat_id, org_id)
                            if event is not None:
                                now = int(time.time())
                                async with conn.execute(
                                    f"""{_SELECT_ENTRIES}
                                    WHERE f.chat_id = ? AND f.org_id = ? AND f.message_id = ?
                                      AND f.edit_id = ? AND f.created_at > ?""",
                                    (chat_id, org_id, event.message_id, event.edit_id,
                                     now - RETENTION_SECONDS),
                                ) as cur:
                                    rows = await cur.fetchall()
                                items = await _feed_items(conn, rows, chat_id, now)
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
            """SELECT c.chat_id, c.title FROM chats c
               JOIN message_feed_groups g ON g.chat_id = c.chat_id
               WHERE c.org_id = ? AND c.enabled = 1 ORDER BY c.title, c.chat_id""",
            (org_id,),
        ) as cur:
            rows = await cur.fetchall()
        return JSONResponse(
            {
                "items": [
                    {"chat_id": str(row["chat_id"]), "title": row["title"] or str(row["chat_id"])}
                    for row in rows
                ]
            },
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
        limit: Annotated[int, Query(ge=1, le=_PAGE)] = _PAGE,
    ):
        conn, org_id = scope
        if not -_MAX_ID <= chat_id < 0:
            raise HTTPException(404, "чат не найден", headers=_PRIVATE)
        await _check_chat(conn, chat_id, org_id)
        if (bucket_start is None) != (bucket_end is None) or (
            bucket_start is not None and bucket_end is not None and bucket_start >= bucket_end
        ):
            raise HTTPException(422, "нужен корректный интервал [начало, конец)", headers=_PRIVATE)
        now = int(time.time())
        lower = max(now - RETENTION_SECONDS + 1, bucket_start or 0)
        upper = bucket_end if bucket_end is not None else _MAX_ID
        interval = (chat_id, org_id, lower, upper)
        # Match the dashboard's moderation-event window, not the feed TTL window.
        # EXISTS keeps a feed entry unique even if the message was checked twice.
        checked = ""
        checked_params = ()
        if bucket_start is not None:
            checked = """AND EXISTS (
                SELECT 1 FROM events e
                WHERE e.chat_id = f.chat_id AND e.message_id = f.message_id
                  AND e.created_at >= ? AND e.created_at < ?
                  AND e.verdict IN ('allow', 'review', 'block')
            )"""
            checked_params = (bucket_start, bucket_end)
        total = None
        if bucket_start is not None and before is None and before_at is None:
            async with conn.execute(
                f"""SELECT count(*) FROM message_feed_list f
                    WHERE f.chat_id = ? AND f.org_id = ? AND f.created_at >= ? AND f.created_at < ?
                    {checked}""",
                (*interval, *checked_params),
            ) as cur:
                total = (await cur.fetchone())[0]
        async with conn.execute(
            f"""{_SELECT_ENTRIES}
                WHERE f.chat_id = ? AND f.org_id = ? AND f.created_at >= ? AND f.created_at < ?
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
        items = await _feed_items(conn, rows[:limit], chat_id, now)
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
        async with conn.execute(
            """SELECT f.media, f.media_type, f.media_extension FROM message_feed_entries f
               JOIN chats c ON c.chat_id = f.chat_id AND c.org_id = f.org_id
               JOIN message_feed_groups g ON g.chat_id = c.chat_id
               WHERE f.chat_id = ? AND f.message_id = ? AND f.org_id = ? AND f.created_at > ?
                 AND c.enabled = 1 AND f.media IS NOT NULL AND f.edit_id = ?""",
            (chat_id, message_id, org_id, int(time.time()) - RETENTION_SECONDS, edit_id),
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
            f'{disposition}; filename="telegram-{message_id}.{extension or "bin"}"'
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
