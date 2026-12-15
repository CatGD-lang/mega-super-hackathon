"""Private message feed for the standalone SQLite deployment."""

import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from starlette.responses import JSONResponse

from app.services import portal
from app.services.feed_policy import RETENTION_SECONDS
from app.services.feed_punishments import active_punishments
from web import db_api
from web.security import SESSION_COOKIE

_PAGE = 100
_MAX_ID = 2**63 - 1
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


def message_feed_router(db_path: Path) -> APIRouter:
    router = APIRouter(prefix="/api/message-feed")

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

    @router.get("/chats")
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

    @router.get("/chats/{chat_id}/messages")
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
        async with conn.execute(
            """SELECT 1 FROM chats c JOIN message_feed_groups g ON g.chat_id = c.chat_id
               WHERE c.chat_id = ? AND c.org_id = ? AND c.enabled = 1""",
            (chat_id, org_id),
        ) as cur:
            if await cur.fetchone() is None:
                raise HTTPException(404, "чат не найден", headers=_PRIVATE)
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
            f"""SELECT f.edit_id, f.message_id, f.user_id, f.username, f.created_at, f.text,
                      f.reply_to_message_id, f.reply_to_user_id, f.reply_to_username, f.message_url,
                      f.has_media, u.full_name,
                      r.full_name AS reply_to_full_name
               FROM message_feed_list f
               LEFT JOIN seen_users u ON u.chat_id = f.chat_id AND u.user_id = f.user_id
               LEFT JOIN seen_users r ON r.chat_id = f.chat_id AND r.user_id = f.reply_to_user_id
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
        punishments = await active_punishments(
            conn, chat_id, {row["user_id"] for row in rows[:limit] if row["user_id"] is not None},
            now=now,
        )
        items = []
        for row in rows[:limit]:
            item = dict(row)
            item["edited"] = bool(item["edit_id"])
            item["chat_id"] = str(chat_id)
            item["punishments"] = punishments.get(item["user_id"], {})
            if item["user_id"] is not None:
                item["user_id"] = str(item["user_id"])
            if item["reply_to_user_id"] is not None:
                item["reply_to_user_id"] = str(item["reply_to_user_id"])
            item["media_url"] = (
                f"/api/message-feed/chats/{chat_id}/messages/{item['message_id']}/media"
                if item.pop("has_media")
                else None
            )
            if item["media_url"] and item["edited"]:
                item["media_url"] += f"?edit_id={item['edit_id']}"
            items.append(item)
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

    @router.get("/chats/{chat_id}/messages/{message_id}/media")
    async def media(
        chat_id: int,
        message_id: int,
        scope: Annotated[tuple[aiosqlite.Connection, int], Depends(authorized)],
        edit_id: Annotated[int, Query(ge=0, le=_MAX_ID)] = 0,
    ):
        conn, org_id = scope
        if not (-_MAX_ID <= chat_id < 0 and 0 < message_id <= _MAX_ID):
            raise HTTPException(404, "файл не найден", headers=_PRIVATE)
        async with conn.execute(
            """SELECT f.media, f.media_type FROM message_feed_entries f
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
        if mime not in _INLINE:
            mime = "application/octet-stream"
            headers["Content-Disposition"] = f'attachment; filename="telegram-{message_id}"'
        return Response(row["media"], media_type=mime, headers=headers)

    return router
