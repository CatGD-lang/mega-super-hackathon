"""HTTP-API ручных действий над строкой ленты сообщений (SQLite-демо).

Сайт никогда не обращается к Telegram напрямую: POST только ставит действие в
устойчивую очередь ``feed_actions`` и отвечает ``202``; единственный
потребитель очереди — процесс бота (``app.services.feed_actions``).

Правила среза:

* путь — единственный источник ``chat_id``/``message_id``; тело содержит
   ``action`` и, для снятия наказания, ID ожидаемой записи. ``user_id`` нет;
* право — ``PERM_MODERATE`` в активной организации сессии; нет сессии — 401,
  нет права/членства — 403, чужой чат/сообщение/действие — 404;
* сообщение должно принадлежать активной организации, чат — быть включённым и
  отдаваться ленте, а строка — не старше срока хранения ленты;
* POST защищён double-submit CSRF всегда, даже если глобальная проверка
  выключена настройкой;
* повторный клик по тому же действию, пока предыдущее не завершилось, — 409;
  слишком частые действия одного модератора — 429;
* в ответе нет ``chat_id``/``message_id``/``user_id`` и сырых ошибок Telegram;
  ``202`` означает «поставлено в очередь», а не успешное исполнение.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import JSONResponse

from app.services import portal
from app.services.feed_action_status import public_status
from app.services.feed_policy import RETENTION_SECONDS
from app.services.feed_punishments import RELEASE_KINDS, active_punishments
from web import db_api
from web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, csrf_verify

#: Срок жизни строки ленты; тот же, что у чтения ленты (``web/message_feed.py``).
FEED_TTL_SECONDS = RETENTION_SECONDS
MAX_BIGINT = 2**63 - 1

#: Сколько действий один модератор может поставить за окно.
RATE_WINDOW_SECONDS = 60
RATE_MAX_ACTIONS = 20

#: Публичные статусы; ``unknown`` — исход не подтверждён и повтор запрещён.
STATUSES = ("queued", "running", "succeeded", "failed", "unknown")

ActionKind = Literal["mute", "ban", "kick", "pin", "unpin", "delete", "unmute", "unban"]

_PRIVATE = {
    "Cache-Control": "private, no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


class FeedActionBody(BaseModel):
    """ID наказания защищает от снятия более новой санкции по старой карточке."""

    model_config = ConfigDict(extra="forbid")

    action: ActionKind
    punishment_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")

    @model_validator(mode="after")
    def check_release_id(self):
        if (self.action in RELEASE_KINDS) != (self.punishment_id is not None):
            raise ValueError("punishment_id требуется только для снятия наказания")
        return self


def _require_csrf(request: Request) -> None:
    """Ручные действия требуют CSRF-пару, даже если глобально она выключена."""
    if not csrf_verify(request.cookies.get(CSRF_COOKIE), request.headers.get(CSRF_HEADER)):
        raise HTTPException(403, "нужен CSRF-токен", headers=_PRIVATE)


def _invalid_ids(chat_id: int, message_id: int) -> bool:
    return not (-MAX_BIGINT <= chat_id < 0 and 0 < message_id <= MAX_BIGINT)


async def _authorize(
    conn: aiosqlite.Connection, request: Request
) -> tuple[dict[str, object], int]:
    """Сессия плюс ``PERM_MODERATE`` в её активной организации."""
    session = await portal.resolve_session(conn, request.cookies.get(SESSION_COOKIE) or "")
    if session is None:
        raise HTTPException(401, "нужен вход на сайт", headers=_PRIVATE)
    org_id = session.get("active_org_id")
    if not org_id:
        raise HTTPException(403, "недостаточно прав", headers=_PRIVATE)
    perms = await portal.member_permissions(conn, int(org_id), session["telegram_id"])
    if portal.PERM_MODERATE not in perms:
        raise HTTPException(403, "недостаточно прав", headers=_PRIVATE)
    return session, int(org_id)


async def _check_scope(
    conn: aiosqlite.Connection, *, chat_id: int, message_id: int, org_id: int
) -> int | None:
    """Проверить чат/сообщение и вернуть автора строки (или ``None``).

    ``404`` — чат не в этой организации, выключен или не отдаётся ленте;
    ``404`` — строки нет или истёк её срок хранения.
    """
    async with conn.execute(
        """SELECT 1 FROM chats c
           JOIN message_feed_groups g ON g.chat_id = c.chat_id
           WHERE c.chat_id = ? AND c.org_id = ? AND c.enabled = 1""",
        (chat_id, org_id),
    ) as cur:
        if await cur.fetchone() is None:
            raise HTTPException(404, "чат не найден", headers=_PRIVATE)
    async with conn.execute(
        """SELECT user_id FROM message_feed_entries
           WHERE chat_id = ? AND message_id = ? AND org_id = ? AND created_at > ?
           ORDER BY created_at DESC, edit_id DESC LIMIT 1""",
        (chat_id, message_id, org_id, int(time.time()) - FEED_TTL_SECONDS),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        raise HTTPException(404, "сообщение не найдено", headers=_PRIVATE)
    user_id = row["user_id"]
    return int(user_id) if user_id is not None else None


#: Соединение, сессия и активная организация одного запроса.
Scope = tuple[aiosqlite.Connection, dict[str, object], int]


def feed_actions_router(db_path: Path) -> APIRouter:
    router = APIRouter(prefix="/api/message-feed", tags=["message-feed-actions"])

    async def read_scope(request: Request) -> AsyncIterator[Scope]:
        try:
            async with db_api.open_db(db_path) as conn:
                await conn.execute("BEGIN")
                session, org_id = await _authorize(conn, request)
                yield conn, session, org_id
        except aiosqlite.Error as exc:
            raise HTTPException(503, "лента пока недоступна", headers=_PRIVATE) from exc

    async def write_scope(request: Request) -> AsyncIterator[Scope]:
        try:
            async with db_api.open_db_rw(db_path) as conn:
                # Один писатель: проверки, лимит и вставка видят одну картинку.
                await conn.execute("BEGIN IMMEDIATE")
                try:
                    session, org_id = await _authorize(conn, request)
                    yield conn, session, org_id
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    raise
        except aiosqlite.Error as exc:
            raise HTTPException(503, "лента пока недоступна", headers=_PRIVATE) from exc

    @router.post(
        "/chats/{chat_id}/messages/{message_id}/actions",
        status_code=202,
    )
    async def enqueue_action(
        body: FeedActionBody,
        request: Request,
        scope: Scope = Depends(write_scope),  # noqa: B008
        chat_id: int = PathParam(ge=-MAX_BIGINT, le=-1),  # noqa: B008
        message_id: int = PathParam(gt=0, le=MAX_BIGINT),  # noqa: B008
    ) -> JSONResponse:
        conn, session, org_id = scope
        _require_csrf(request)
        if _invalid_ids(chat_id, message_id):
            raise HTTPException(404, "чат не найден", headers=_PRIVATE)
        actor_id = int(session["telegram_id"])
        target_user_id = await _check_scope(
            conn, chat_id=chat_id, message_id=message_id, org_id=org_id
        )

        now = int(time.time())
        if body.punishment_id is not None:
            users = {target_user_id} if target_user_id is not None else set()
            active = await active_punishments(conn, chat_id, users, now=now)
            current = active.get(target_user_id, {}).get(RELEASE_KINDS[body.action])
            if current is None or current["id"] != body.punishment_id:
                raise HTTPException(409, "наказание изменилось или истекло", headers=_PRIVATE)
        async with conn.execute(
            """SELECT COUNT(*) FROM feed_actions
               WHERE org_id = ? AND actor_telegram_id = ? AND created_at > ?""",
            (org_id, actor_id, now - RATE_WINDOW_SECONDS),
        ) as cur:
            recent = int((await cur.fetchone())[0])
        if recent >= RATE_MAX_ACTIONS:
            raise HTTPException(429, "слишком много действий подряд", headers=_PRIVATE)

        try:
            cursor = await conn.execute(
                """INSERT INTO feed_actions
                       (chat_id, message_id, org_id, actor_telegram_id, action,
                         target_user_id, session_digest, status, created_at, updated_at,
                         punishment_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                (
                    chat_id,
                    message_id,
                    org_id,
                    actor_id,
                    body.action,
                    target_user_id,
                    hashlib.sha256(
                        (request.cookies.get(SESSION_COOKIE) or "").encode("utf-8")
                    ).hexdigest(),
                    now,
                    now,
                    int(body.punishment_id) if body.punishment_id is not None else None,
                ),
            )
        except sqlite3.IntegrityError as exc:
            # Частичный уникальный индекс: действие уже ждёт или исполняется.
            raise HTTPException(
                409, "действие уже в очереди", headers=_PRIVATE
            ) from exc
        action_id = int(cursor.lastrowid or 0)
        return JSONResponse(
            {"id": str(action_id), "status": "queued"}, status_code=202, headers=_PRIVATE
        )

    @router.get("/actions/{action_id}")
    async def action_status(
        scope: Scope = Depends(read_scope),  # noqa: B008
        action_id: int = PathParam(gt=0, le=MAX_BIGINT),  # noqa: B008
    ) -> JSONResponse:
        conn, _session, org_id = scope
        async with conn.execute(
            """SELECT a.id, a.status, a.claimed_at, a.action, c.chat_id, a.target_user_id
               FROM feed_actions a
               LEFT JOIN message_feed_groups g ON g.chat_id = a.chat_id
               LEFT JOIN chats c ON c.chat_id = g.chat_id AND c.org_id = a.org_id
                                AND c.enabled = 1
               WHERE a.id = ? AND a.org_id = ?""",
            (action_id, org_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(404, "действие не найдено", headers=_PRIVATE)
        status = public_status(str(row["status"]), row["claimed_at"])
        payload = {"id": str(row["id"]), "status": status}
        if (status == "succeeded" and row["chat_id"] is not None
                and row["target_user_id"] is not None
                and row["action"] in {"mute", "ban", *RELEASE_KINDS}):
            user_id = row["target_user_id"]
            active = await active_punishments(conn, row["chat_id"], {user_id}, now=int(time.time()))
            payload["punishments"] = active.get(user_id, {})
        return JSONResponse(payload, headers=_PRIVATE)

    return router


__all__ = [
    "FEED_TTL_SECONDS",
    "FeedActionBody",
    "RATE_MAX_ACTIONS",
    "RATE_WINDOW_SECONDS",
    "STATUSES",
    "feed_actions_router",
]
