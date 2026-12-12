"""HTTP-API очереди обратного удаления (enqueue/status).

Роутер намеренно не подключается сам: пока нет безопасного воркера, очередь
не инжектируется и оба эндпоинта отвечают 503. Тесты и монтаж передают
хранилище явно — через ``actions_router(queue=...)`` либо
``set_sync_actions_queue(app, queue)``.

Правила среза:

* путь ``org_id`` — единственный источник организации; событие ищется ровно
  по ``(event_id, event_created_at)``, дополнительные поля тела запрещены;
* право — ``PERM_MODERATE`` в этой же организации; нет сессии — 401,
  нет права/членства — 403, чужое событие/действие — 404;
* POST защищён double-submit CSRF, как остальные небезопасные методы веба;
* в ответе только публичный allowlist: без ``bot_id``/``chat_id``/
  ``message_id``/``lease_id`` и сырых ошибок Telegram;
* 202 означает «поставлено в очередь», а не успешное исполнение.
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.db.contract.errors import Unavailable
from app.observability.context import current_request_id
from app.services import portal
from web.security import CSRF_COOKIE, CSRF_HEADER, csrf_verify

#: Имя атрибута ``app.state`` с явно внедрённой очередью.
QUEUE_STATE = "sync_actions_queue"

#: Право на постановку и чтение действий (не ``PERM_QUARANTINE``).
ACTION_PERMISSION = portal.PERM_MODERATE

# Неопределённый результат не допускает повторной отправки.
RETRYABLE_CODES = frozenset({"flood_wait"})
PUBLIC_ERROR_CODES = RETRYABLE_CODES | {
    "network",
    "timeout",
    "unconfirmed",
    "forbidden",
    "no_rights",
    "chat_moved",
    "internal",
    "rejected",
}
PUBLIC_OUTCOMES = frozenset({"deleted", "already_absent"})
MAX_BIGINT = 2**63 - 1

#: Безопасный текст 503, когда очередь не подключена или БД недоступна.
DISABLED_DETAIL = "очередь действий не подключена: нужен безопасный воркер"
UNAVAILABLE_DETAIL = "хранилище данных недоступно"

T = TypeVar("T")


class DeleteMessageBody(BaseModel):
    """Тело POST: только ключ события, никаких бот/чат/сообщение-полей."""

    model_config = ConfigDict(extra="forbid")

    event_id: int = Field(strict=True, gt=0, le=MAX_BIGINT)
    event_created_at: int = Field(strict=True, ge=0, le=MAX_BIGINT)


def set_sync_actions_queue(app: Any, queue: Any | None) -> None:
    """Явно подключить (или отключить) очередь действий к приложению."""
    app.state.sync_actions_queue = queue


def get_sync_actions_queue(request: Request) -> Any:
    """Очередь из ``app.state``; без неё эндпоинт недоступен (503)."""
    queue = getattr(request.app.state, QUEUE_STATE, None)
    if queue is None:
        raise HTTPException(status_code=503, detail=DISABLED_DETAIL)
    return queue


async def _adapted(call: Awaitable[T]) -> T:
    """Превратить недоступность бэкенда в 503, как в остальном веб-API."""
    try:
        return await call
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL) from exc


async def _session(bundle: Any, request: Request) -> dict[str, Any] | None:
    """Сессия портала по cookie или ``None``."""
    token = request.cookies.get("portal_sid") or ""
    return await _adapted(bundle.portal.resolve_session(token))


async def _authorize(bundle: Any, request: Request, org_id: int) -> dict[str, Any]:
    """Сессия плюс ``PERM_MODERATE`` ровно в организации из пути."""
    session = await _session(bundle, request)
    if session is None:
        raise HTTPException(status_code=401, detail="нужен вход на сайт")
    try:
        await _adapted(
            bundle.portal.ensure_permission(org_id, int(session["telegram_id"]), ACTION_PERMISSION)
        )
    except portal.PortalError as exc:
        raise HTTPException(status_code=403, detail="недостаточно прав") from exc
    return session


def _request_id(request: Request) -> str | None:
    """Серверный request-id из контекста (middleware), не из тела."""
    value = current_request_id()
    if value:
        return value
    return getattr(request.state, "request_id", None)


def _require_csrf(request: Request) -> None:
    """Destructive actions require CSRF even if global enforcement is off."""
    if not csrf_verify(request.cookies.get(CSRF_COOKIE), request.headers.get(CSRF_HEADER)):
        raise HTTPException(status_code=403, detail="нужен CSRF-токен")


def _enqueue_error(code: str) -> HTTPException:
    """Безопасное отображение отказов постановки в очередь."""
    if code == "not_found":
        return HTTPException(status_code=404, detail="событие не найдено")
    if code in {"bot_unresolved", "message_missing", "chat_moved"}:
        return HTTPException(status_code=409, detail={"code": code})
    return HTTPException(status_code=409, detail={"code": "enqueue_failed"})


def _error(action: Any) -> dict[str, Any] | None:
    """Публичная ошибка: только allowlist-код и флаг повторяемости."""
    code = action.last_error_code
    if code is None:
        return None
    if code not in PUBLIC_ERROR_CODES:
        code = "internal"
    return {"code": code, "retryable": code in RETRYABLE_CODES and action.status == "pending"}


def _accepted(action: Any) -> dict[str, Any]:
    """Короткий ответ постановки: без полей исполнения."""
    return {
        "action_id": action.id,
        "status": action.public_status,
        "created_at": action.created_at,
    }


def _status(action: Any) -> dict[str, Any]:
    """Публичный статус: без маршрута, аренды и чужих идентификаторов."""
    data: dict[str, Any] = {
        "action_id": action.id,
        "kind": action.kind,
        "status": action.public_status,
        "attempts": action.attempts,
        "created_at": action.created_at,
        "updated_at": action.updated_at,
        "finished_at": action.finished_at,
    }
    if action.result in PUBLIC_OUTCOMES:
        data["outcome"] = action.result
    error = _error(action)
    if error is not None:
        data["error"] = error
    return data


def actions_router(*, queue: Any | None = None) -> APIRouter:
    """Собрать роутер ``/api/orgs/{org_id}/actions``.

    ``queue`` — явная инъекция хранилища на время сборки; ``None`` означает
    «ждать ``set_sync_actions_queue``», а без неё эндпоинты отдают 503.
    """
    router = APIRouter(prefix="/api/orgs/{org_id}/actions", tags=["actions"])

    def _queue(request: Request) -> Any:
        if queue is not None:
            return queue
        return get_sync_actions_queue(request)

    def _bundle(request: Request) -> Any:
        bundle = getattr(request.app.state, "bundle", None)
        if bundle is None:
            raise HTTPException(status_code=503, detail="хранилище данных не подключено")
        return bundle

    @router.post("/delete-message", status_code=202)
    async def enqueue_delete(
        body: DeleteMessageBody,
        request: Request,
        response: Response,
        org_id: int = Path(gt=0, le=MAX_BIGINT),  # noqa: B008
        store: Any = Depends(_queue),  # noqa: B008
        bundle: Any = Depends(_bundle),  # noqa: B008
    ) -> dict[str, Any]:
        """Поставить удаление события в очередь; 202 — принято, не исполнено."""
        session = await _authorize(bundle, request, org_id)
        _require_csrf(request)
        try:
            result = await store.enqueue(
                org_id=org_id,
                event_id=body.event_id,
                event_created_at=body.event_created_at,
                actor_id=int(session["telegram_id"]),
                request_id=_request_id(request),
            )
        except Unavailable as exc:
            raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL) from exc
        except Exception as exc:  # noqa: BLE001 - отказ очереди несёт безопасный code
            code = getattr(exc, "code", None)
            if isinstance(code, str):
                raise _enqueue_error(code) from exc
            raise
        payload = _accepted(result.action)
        if not result.created:
            response.status_code = 200
            payload = {**payload, "deduplicated": True, "updated_at": result.action.updated_at}
        return payload

    @router.get("/{action_id}")
    async def action_status(
        request: Request,
        response: Response,
        org_id: int = Path(gt=0, le=MAX_BIGINT),  # noqa: B008
        action_id: int = Path(gt=0, le=MAX_BIGINT),  # noqa: B008
        store: Any = Depends(_queue),  # noqa: B008
        bundle: Any = Depends(_bundle),  # noqa: B008
    ) -> dict[str, Any]:
        """Публичный статус действия только в организации из пути."""
        await _authorize(bundle, request, org_id)
        try:
            action = await store.get(org_id, action_id)
        except Unavailable as exc:
            raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL) from exc
        if action is None:
            raise HTTPException(
                status_code=404,
                detail="действие не найдено",
                headers={"Cache-Control": "no-store"},
            )
        response.headers["Cache-Control"] = "no-store"
        return _status(action)

    return router


__all__ = [
    "ACTION_PERMISSION",
    "DeleteMessageBody",
    "QUEUE_STATE",
    "RETRYABLE_CODES",
    "actions_router",
    "get_sync_actions_queue",
    "set_sync_actions_queue",
]
