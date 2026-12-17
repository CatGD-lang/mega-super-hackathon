"""HTTP-API ручных действий над строкой ленты сообщений (SQLite-демо).

Сайт никогда не обращается к API провайдера напрямую: POST только ставит действие в
устойчивую очередь ``feed_actions`` и отвечает ``202``; единственный
потребитель действия — процесс его платформы и бота.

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
from typing import Any, Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import JSONResponse

from app.services.feed_action_status import STATUSES, public_status
from app.services.feed_policy import RETENTION_SECONDS
from app.services.feed_punishments import RELEASE_KINDS
from app.vk.transport.events import CHAT_BASE
from web import db_api
from web.message_feed import (
    VkFeedGrants,
    _authorize,
    _check_chat,
    _feed_punishments,
    _find_chat,
    _live_vk_actions,
    _vk_action_grants,
)
from web.security import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE, csrf_verify, origin_allowed

#: Срок жизни строки ленты; тот же, что у чтения ленты (``web/message_feed.py``).
FEED_TTL_SECONDS = RETENTION_SECONDS
MAX_BIGINT = 2**63 - 1

#: Сколько действий один модератор может поставить за окно.
RATE_WINDOW_SECONDS = 60
RATE_MAX_ACTIONS = 20

ActionKind = Literal["mute", "ban", "kick", "pin", "unpin", "delete", "unmute", "unban"]
_VK_EFFECTS = {
    "delete": {"deleted", "already_absent"},
    "kick": {"native"},
    "pin": {"native"},
    **{action: {"emulated"} for action in ("mute", "ban", "unmute", "unban")},
}
_PUBLIC_ERRORS = {"forbidden", "no_rights", "chat_moved", "unsupported", "unconfirmed"}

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


#: Соединение, сессия и активная организация одного запроса.
Scope = tuple[aiosqlite.Connection, dict[str, Any], int]


def feed_actions_router(db_path: Path, *, vk_grants: VkFeedGrants | None = None) -> APIRouter:
    """A VK admission grant must mirror an independently authorized worker scope.

    Never derive grants from a portal role, capability sent by the browser or a webhook secret.
    """
    router = APIRouter(prefix="/api/message-feed", tags=["message-feed-actions"])
    grants = _vk_action_grants(vk_grants)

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
        scope: Scope = Depends(write_scope, scope="function"),  # noqa: B008
        chat_id: int = PathParam(ge=-MAX_BIGINT, le=-1),  # noqa: B008
        message_id: int = PathParam(gt=0, le=MAX_BIGINT),  # noqa: B008
    ) -> JSONResponse:
        conn, session, org_id = scope
        _require_csrf(request)
        if _invalid_ids(chat_id, message_id):
            raise HTTPException(404, "чат не найден", headers=_PRIVATE)
        actor_id = int(session["telegram_id"])
        actor_platform = session["platform"]
        chat = await _check_chat(conn, chat_id, org_id)
        is_vk = chat.platform == "vk"
        origin = request.headers.get("origin")
        # Legacy Telegram callers may omit Origin, but browser cross-origin writes are denied.
        if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"} or (
            (is_vk or origin is not None)
            and not origin_allowed(origin, None, allowed={str(request.base_url)})
        ):
            raise HTTPException(403, "внешний доступ запрещён", headers=_PRIVATE)
        now = int(time.time())
        # VK workers bind the intent to the original author and timestamp, never a revision.
        source = "message_feed" if is_vk else "message_feed_entries"
        tail = "AND created_at <= ?" if is_vk else "ORDER BY created_at DESC, edit_id DESC LIMIT 1"
        params = (*chat.entry_scope, message_id, now - FEED_TTL_SECONDS)
        async with conn.execute(
            f"""SELECT user_id FROM {source} WHERE platform = ? AND chat_id = ? AND org_id = ?
                AND message_id = ? AND created_at > ? {tail}""",
            (*params, now + 60) if is_vk else params,
        ) as cur:
            original = await cur.fetchone()
        if original is None:
            raise HTTPException(404, "сообщение не найдено", headers=_PRIVATE)
        target_user_id = original["user_id"]
        if is_vk:
            supported = body.action in grants.get((chat.bot_id, chat_id, org_id), ())
            if not supported:
                live = await _live_vk_actions(conn, org_id, chat_id=chat_id)
                supported = body.action in live.get((chat.bot_id, chat_id), ())
            if not supported:
                raise HTTPException(403, "действие недоступно", headers=_PRIVATE)
            if not isinstance(target_user_id, int) or not 0 < target_user_id < CHAT_BASE or (
                actor_platform == "vk" and actor_id == target_user_id
            ):
                raise HTTPException(403, "действие недоступно", headers=_PRIVATE)
        elif actor_platform != "telegram":
            # The existing Telegram worker can verify only Telegram portal-session digests.
            raise HTTPException(403, "действие недоступно", headers=_PRIVATE)

        if body.punishment_id is not None:
            users = {target_user_id} if target_user_id is not None else set()
            active = await _feed_punishments(conn, chat, users, now=now)
            current = active.get(target_user_id, {}).get(RELEASE_KINDS[body.action])
            if current is None or current["id"] != body.punishment_id:
                raise HTTPException(409, "наказание изменилось или истекло", headers=_PRIVATE)
        async with conn.execute(
            """SELECT COUNT(*) FROM feed_actions
               WHERE org_id = ? AND actor_platform = ? AND actor_telegram_id = ?
                 AND created_at > ?""",
            (org_id, actor_platform, actor_id, now - RATE_WINDOW_SECONDS),
        ) as cur:
            recent = int((await cur.fetchone())[0])
        if recent >= RATE_MAX_ACTIONS:
            raise HTTPException(429, "слишком много действий подряд", headers=_PRIVATE)

        try:
            cursor = await conn.execute(
                """INSERT INTO feed_actions
                       (platform, bot_id, chat_id, message_id, org_id, actor_platform,
                          actor_telegram_id, action,
                         target_user_id, session_digest, status, created_at, updated_at,
                         punishment_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
                (
                    chat.platform,
                    chat.bot_id if is_vk else None,
                    chat_id,
                    message_id,
                    org_id,
                    actor_platform,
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
            """SELECT a.id, a.status, a.claimed_at, a.action, a.chat_id, a.target_user_id,
                      a.platform, a.bot_id, a.effect, a.error_code, a.lease_expires_at
               FROM feed_actions a
               WHERE a.id = ? AND a.org_id = ?""",
            (action_id, org_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HTTPException(404, "действие не найдено", headers=_PRIVATE)
        chat = await _find_chat(conn, row["chat_id"], org_id)
        is_vk = row["platform"] == "vk"
        if chat is None or chat.platform != row["platform"] or (
            is_vk and chat.bot_id != row["bot_id"]
        ):
            raise HTTPException(404, "действие не найдено", headers=_PRIVATE)
        now = int(time.time())
        status = public_status(row["status"], row["claimed_at"], now=now)
        if is_vk and row["status"] == "running" and row["lease_expires_at"] is not None:
            status = "unknown" if row["lease_expires_at"] <= now else "running"
        if (is_vk and status == "succeeded"
                and row["effect"] not in _VK_EFFECTS.get(row["action"], ())):
            status = "unknown"
        payload = {"id": str(row["id"]), "status": status}
        if is_vk:
            if status == "succeeded":
                payload["effect"] = row["effect"]
            elif status in {"failed", "unknown"}:
                code = "unconfirmed" if status == "unknown" else row["error_code"]
                if code in _PUBLIC_ERRORS:
                    payload["error_code"] = code
        if (status == "succeeded" and row["target_user_id"] is not None
                and row["action"] in {"mute", "ban", *RELEASE_KINDS}):
            user_id = row["target_user_id"]
            active = await _feed_punishments(conn, chat, {user_id}, now=now)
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
