"""HTTP enqueue/status очереди обратного удаления с явной инъекцией очереди.

Тесты не поднимают PostgreSQL: очередь подменяется маленьким фейком, который
повторяет контракт ``PgSyncDeleteStore`` (``enqueue``/``get``). Отдельно
проверяется, что без инъекции эндпоинты недоступны (503), а не работают
«наполовину» до появления безопасного воркера.

Покрытые инварианты:

* POST принимает только ключ события ``(event_id, event_created_at)``;
* без сессии — 401, без ``PERM_MODERATE`` в организации из пути — 403;
* double-submit CSRF обязателен для POST, когда включён настройкой;
* чужое событие/действие — 404, отказы скоупа — 409 с безопасным кодом;
* 202 — только постановка в очередь, а не успех исполнения;
* публичный статус не содержит route/lease/чужих идентификаторов;
* ``request_id`` берётся из серверного контекста, не из тела.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

pytest.importorskip("httpx", reason="HTTP-тесты требуют httpx: web/requirements.txt")

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient, Response  # noqa: E402

from app.db.contract.errors import Unavailable  # noqa: E402
from app.observability.context import RequestIdMiddleware  # noqa: E402
from app.services import portal  # noqa: E402
from web.actions_api import actions_router, set_sync_actions_queue  # noqa: E402

ORG = 7
FOREIGN_ORG = 8
ACTOR = 101
REQUEST_ID = "req-abc-123"
NOW = 1_780_000_000

PUBLIC_STATUS = {
    "pending": "queued",
    "running": "running",
    "done": "succeeded",
    "dead": "failed",
}


@dataclass
class Action:
    """Минимальная копия ``SyncAction`` для публичных полей."""

    id: int = 42
    kind: str = "delete_message"
    status: str = "pending"
    attempts: int = 0
    last_error_code: str | None = None
    result: str | None = None
    created_at: int = NOW
    updated_at: int = NOW
    finished_at: int | None = None

    @property
    def public_status(self) -> str:
        return PUBLIC_STATUS[self.status]


@dataclass
class EnqueueResult:
    created: bool
    action: Action


class QueueRejected(Exception):
    """Отказ очереди с безопасным кодом (как ``EnqueueError``)."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass
class FakeQueue:
    """Фейковая очередь: запоминает аргументы и отдаёт заранее заданный ответ."""

    result: EnqueueResult | None = None
    get_action: Action | None = None
    error: Exception | None = None
    get_error: Exception | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)
    gets: list[tuple[int, int]] = field(default_factory=list)

    async def enqueue(self, **kwargs: Any) -> EnqueueResult:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result

    async def get(self, org_id: int, action_id: int) -> Action | None:
        self.gets.append((org_id, action_id))
        if self.get_error is not None:
            raise self.get_error
        return self.get_action


@dataclass
class FakePortal:
    """Портал с сессией и правами строго по организациям."""

    session: dict[str, Any] | None
    perms: dict[int, set[str]]
    ensure_calls: list[tuple[int, int, str]] = field(default_factory=list)

    async def resolve_session(self, token: str) -> dict[str, Any] | None:
        return self.session if token else None

    async def ensure_permission(self, org_id: int, telegram_id: int, perm: str) -> None:
        self.ensure_calls.append((org_id, telegram_id, perm))
        if perm not in self.perms.get(org_id, set()):
            raise portal.PortalError("forbidden", "нет прав")


def build_app(
    queue: FakeQueue | None = None,
    *,
    portal_store: FakePortal | None = None,
    csrf: bool = False,
    bundle: bool = True,
) -> FastAPI:
    """Приложение только с нашим роутером; очередь внедряется явно."""
    app = FastAPI(title="actions-test", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.csrf_required = csrf
    if bundle and portal_store is not None:
        app.state.bundle = _Bundle(portal_store)
    if queue is not None:
        set_sync_actions_queue(app, queue)
    app.include_router(actions_router())
    app.add_middleware(RequestIdMiddleware)
    return app


@dataclass
class _Bundle:
    portal: FakePortal


def allowed_portal() -> FakePortal:
    return FakePortal(
        session={"telegram_id": ACTOR, "active_org_id": ORG},
        perms={ORG: {portal.PERM_MODERATE}},
    )


async def call(
    app: FastAPI,
    method: str,
    path: str,
    *,
    cookies: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    json: dict[str, Any] | None = None,
) -> Response:
    transport = ASGITransport(app=app)
    if method == "POST":
        cookies = {"portal_csrf": "csrf-token", **(cookies or {})}
        headers = {"X-CSRF-Token": "csrf-token", **(headers or {})}
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, cookies=cookies, headers=headers, json=json)


def auth_cookies() -> dict[str, str]:
    return {"portal_sid": "session-token"}


async def test_default_has_no_queue_and_returns_503() -> None:
    app = build_app(portal_store=allowed_portal())
    post = await call(
        app,
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        json={"event_id": 1, "event_created_at": NOW},
    )
    get = await call(app, "GET", f"/api/orgs/{ORG}/actions/42", cookies=auth_cookies())
    assert post.status_code == 503
    assert get.status_code == 503
    assert "безопасный воркер" in post.json()["detail"]


async def test_post_requires_session_and_moderate() -> None:
    queue = FakeQueue(result=EnqueueResult(True, Action()))
    anonymous = await call(
        build_app(queue, portal_store=allowed_portal()),
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        json={"event_id": 1, "event_created_at": NOW},
    )
    assert anonymous.status_code == 401
    assert queue.calls == []

    weak = FakePortal(session={"telegram_id": ACTOR}, perms={ORG: {portal.PERM_QUARANTINE}})
    forbidden = await call(
        build_app(queue, portal_store=weak),
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        json={"event_id": 1, "event_created_at": NOW},
    )
    assert forbidden.status_code == 403
    assert queue.calls == []


async def test_post_accepts_only_event_key_and_returns_202() -> None:
    queue = FakeQueue(result=EnqueueResult(True, Action(status="pending")))
    app = build_app(queue, portal_store=allowed_portal())

    extra = await call(
        app,
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        json={"event_id": 1, "event_created_at": NOW, "bot_id": 9},
    )
    assert extra.status_code == 422
    assert queue.calls == []

    ok = await call(
        app,
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        headers={"X-Request-ID": REQUEST_ID},
        json={"event_id": 1, "event_created_at": NOW},
    )
    assert ok.status_code == 202
    assert ok.json() == {"action_id": 42, "status": "queued", "created_at": NOW}
    assert queue.calls == [
        {
            "org_id": ORG,
            "event_id": 1,
            "event_created_at": NOW,
            "actor_id": ACTOR,
            "request_id": REQUEST_ID,
        }
    ]
    assert set(ok.json()) == {"action_id", "status", "created_at"}


async def test_post_duplicate_returns_200_and_deduplicated() -> None:
    queue = FakeQueue(result=EnqueueResult(False, Action(status="done", result="deleted")))
    response = await call(
        build_app(queue, portal_store=allowed_portal()),
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        json={"event_id": 1, "event_created_at": NOW},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "succeeded"
    assert body["deduplicated"] is True
    assert "result" not in body and "lease_id" not in body


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("not_found", 404),
        ("bot_unresolved", 409),
        ("message_missing", 409),
        ("chat_moved", 409),
    ],
)
async def test_post_maps_scope_errors(code: str, status: int) -> None:
    queue = FakeQueue(error=QueueRejected(code))
    response = await call(
        build_app(queue, portal_store=allowed_portal()),
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        json={"event_id": 1, "event_created_at": NOW},
    )
    assert response.status_code == status
    if status == 409:
        assert response.json()["detail"] == {"code": code}


async def test_post_maps_unavailable_to_503() -> None:
    queue = FakeQueue(error=Unavailable("down"))
    response = await call(
        build_app(queue, portal_store=allowed_portal()),
        "POST",
        f"/api/orgs/{ORG}/actions/delete-message",
        cookies=auth_cookies(),
        json={"event_id": 1, "event_created_at": NOW},
    )
    assert response.status_code == 503


async def test_post_requires_csrf_even_when_globally_disabled() -> None:
    queue = FakeQueue(result=EnqueueResult(True, Action()))
    app = build_app(queue, portal_store=allowed_portal())
    path = f"/api/orgs/{ORG}/actions/delete-message"
    body = {"event_id": 1, "event_created_at": NOW}

    denied = await call(
        app, "POST", path, cookies=auth_cookies(), headers={"X-CSRF-Token": ""}, json=body
    )
    assert denied.status_code == 403
    assert queue.calls == []

    accepted = await call(
        app,
        "POST",
        path,
        cookies={**auth_cookies(), "portal_csrf": "csrf-token"},
        headers={"X-CSRF-Token": "csrf-token"},
        json=body,
    )
    assert accepted.status_code == 202


async def test_status_scoped_and_public_fields_only() -> None:
    action = Action(
        status="dead",
        attempts=3,
        last_error_code="forbidden",
        created_at=NOW - 10,
        updated_at=NOW - 5,
        finished_at=NOW - 5,
    )
    queue = FakeQueue(get_action=action)
    portal_store = FakePortal(
        session={"telegram_id": ACTOR},
        perms={ORG: {portal.PERM_MODERATE}, FOREIGN_ORG: {portal.PERM_MODERATE}},
    )
    app = build_app(queue, portal_store=portal_store)
    response = await call(app, "GET", f"/api/orgs/{ORG}/actions/42", cookies=auth_cookies())

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["attempts"] == 3
    assert body["error"] == {"code": "forbidden", "retryable": False}
    assert set(body) == {
        "action_id",
        "kind",
        "status",
        "attempts",
        "created_at",
        "updated_at",
        "finished_at",
        "error",
    }
    assert queue.gets == [(ORG, 42)]
    assert portal_store.ensure_calls == [(ORG, ACTOR, portal.PERM_MODERATE)]


async def test_status_foreign_or_missing_is_404() -> None:
    queue = FakeQueue(get_action=None)
    missing = await call(
        build_app(queue, portal_store=allowed_portal()),
        "GET",
        f"/api/orgs/{ORG}/actions/999",
        cookies=auth_cookies(),
    )
    assert missing.status_code == 404

    foreign = FakePortal(
        session={"telegram_id": ACTOR},
        perms={FOREIGN_ORG: {portal.PERM_MODERATE}},
    )
    denied = await call(
        build_app(queue, portal_store=foreign),
        "GET",
        f"/api/orgs/{ORG}/actions/42",
        cookies=auth_cookies(),
    )
    assert denied.status_code == 403


async def test_status_success_hides_outcome_keys() -> None:
    queue = FakeQueue(get_action=Action(status="done", result="already_absent"))
    response = await call(
        build_app(queue, portal_store=allowed_portal()),
        "GET",
        f"/api/orgs/{ORG}/actions/42",
        cookies=auth_cookies(),
    )
    body = response.json()
    assert response.status_code == 200
    assert body["status"] == "succeeded"
    assert body["outcome"] == "already_absent"
    assert "error" not in body
    assert not {"bot_id", "chat_id", "message_id", "lease_id", "next_attempt_at"} & set(body)
