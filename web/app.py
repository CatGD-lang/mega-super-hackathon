"""Веб-дашборд «Щит-Контур»: статика сайта + API над ``data/bot.db``.

Запуск из корня репозитория (не из каталога web/, иначе пакет ``app``
ядра бота не найдётся):

    .venv/Scripts/python.exe -m uvicorn web.app:app --port 8090

Маршруты ``/api/*`` монтируются раньше статики и потому имеют приоритет.
Сайт в ``web/site/`` отдаётся как есть: визуал не меняется, меняется только
источник данных — вместо синтетики JS может читать эти эндпоинты.

Два слоя API:

* чтение (``/api/chats``, ``/api/dashboard`` …) — только SELECT, данные
  ограничены активной организацией сессии;
* портал (``/api/auth/*``, ``/api/orgs/*``) — запись в БД через
  ``app.services.portal``: аккаунты, сессии, роли, коды подключения.

Без cookie ``portal_sid`` читающие эндпоинты отвечают ``401``. С cookie данные
всегда ограничены активной организацией сессии.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse

from app.db.factory import create_store, resolve_backend
from app.services import branding, portal
from app.services.profile_avatar import AVATAR_URL, cached_avatar
from web import db_api
from web.feed_actions import feed_actions_router
from web.message_feed import message_feed_router
from web.moderation_view import events_view, graph_view, rules_view
from web.runtime import LegacyProbe
from web.runtime import install as install_runtime
from web.security import clear_session_cookie, set_session_cookie

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
SITE_DIR = WEB_DIR / "site"


class SiteFiles(StaticFiles):
    """Render project branding in HTML; revalidate other static files as usual."""

    def __init__(self, *, db_path: Path | None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.db_path = db_path

    def file_response(
        self,
        full_path: os.PathLike,
        stat_result: os.stat_result,
        scope: Any,
        status_code: int = 200,
    ) -> Response:
        if self.db_path is not None and Path(full_path).suffix == ".html":
            # HTML depends on current DB state, not just the file's mtime or ETag.
            return FileResponse(full_path, stat_result=stat_result, status_code=status_code)
        return super().file_response(full_path, stat_result, scope, status_code)

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        if (
            self.db_path is not None
            and isinstance(response, FileResponse)
            and Path(response.path).suffix == ".html"
        ):
            name = branding.DEFAULT_NAME
            if self.db_path.is_file():
                try:
                    async with db_api.open_db(self.db_path) as conn:
                        name = await branding.project_name(conn)
                except sqlite3.Error as exc:
                    logger.warning("Не удалось прочитать название сайта: %s", exc)
            template = await anyio.Path(response.path).read_text(encoding="utf-8")
            rendered = HTMLResponse(
                template.replace(branding.DEFAULT_NAME, escape(name)),
                status_code=response.status_code,
                headers={"Cache-Control": "no-cache"},
            )
            rendered.headers["ETag"] = '"' + hashlib.sha256(rendered.body).hexdigest() + '"'
            if self.is_not_modified(rendered.headers, Headers(scope=scope)):
                cached = NotModifiedResponse(rendered.headers)
                cached.headers["Cache-Control"] = "no-cache"
                return cached
            return rendered
        if response.status_code in {200, 206, 304}:
            response.headers["Cache-Control"] = "no-cache"
        return response


SESSION_COOKIE = "portal_sid"

#: GET, на которых CSRF-cookie выдаётся даже при выключенном ``SHIELD_CSRF``.
#: Нужны эндпоинтам, которые требуют CSRF всегда (ручные действия ленты).
CSRF_ISSUE_PATHS = frozenset({"/api/auth/me", "/api/message-feed/chats"})

# Сколько соединений держать в пуле PostgreSQL (режим контракта).
DEFAULT_PG_POOL = 10


def _flag_from_env(name: str, default: bool = False) -> bool:
    """Прочитать булеву переменную окружения (``1/true/yes/on``)."""
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _pool_size_from_env() -> int:
    """Размер пула PostgreSQL из ``SHIELD_PG_POOL`` (по умолчанию 10)."""
    raw = (os.environ.get("SHIELD_PG_POOL") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_PG_POOL
    return value if 1 <= value <= 200 else DEFAULT_PG_POOL


def _allowed_origins_from_env() -> set[str] | None:
    """Разрешённые origin'ы из ``SHIELD_ALLOWED_ORIGINS`` (запятая/пробел).

    ``None`` — список не задан, значит разрешены только same-host запросы
    (см. ``web.security.origin_allowed``).
    """
    raw = (os.environ.get("SHIELD_ALLOWED_ORIGINS") or "").strip()
    if not raw:
        return None
    items = {part.strip() for part in raw.replace(";", ",").replace(" ", ",").split(",")}
    return {item for item in items if item} or None


def _make_lifespan(*, backend: str, pg_dsn: str | None, pool_size: int):
    """Lifespan: открыть бандл PostgreSQL на старте и закрыть на остановке.

    В SQLite-демо и при явно переданном ``bundle`` ничего не открывается:
    бандл уже есть либо сайт работает на ``web/db_api.py``.
    """

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if application.state.bundle is None and backend == "pg":
            try:
                application.state.bundle = await create_store(
                    backend="pg", pg_dsn=pg_dsn, pool_size=pool_size
                )
                application.state.owned_bundle = True
                logger.info("PostgreSQL-бандл открыт (pool_size=%s)", pool_size)
            except Exception as exc:  # noqa: BLE001 - сайт должен подняться и деградировать
                logger.error("не удалось открыть PostgreSQL, сайт деградирует: %s", exc)
                application.state.bundle = None
        try:
            yield
        finally:
            bundle = application.state.bundle
            if application.state.owned_bundle and bundle is not None:
                await bundle.close()
                application.state.bundle = None

    return lifespan


# Право, необходимое для чтения каждого эндпоинта дашборда.
READ_PERMISSIONS = {
    "dashboard": portal.PERM_DASHBOARD,
    "chats": portal.PERM_CHATS,
    "events": portal.PERM_JOURNAL,
    "quarantine": portal.PERM_QUARANTINE,
    "rules": portal.PERM_RULES,
    "graph": portal.PERM_GRAPH,
    "users": portal.PERM_USERS,
    "punishments": portal.PERM_USERS,
}


class RegisterBody(BaseModel):
    telegram_id: int
    email: str
    password: str


class LoginBody(BaseModel):
    """Вход: ``login`` (Telegram ID или email) — новый клиент.

    Старые клиенты шлют ``telegram_id``, часть — ``email``. Все три поля
    необязательны на уровне модели, выбор и проверка — в
    ``portal.login_identifier`` (нет идентификатора -> 400 ``bad_login``).
    """

    password: str
    login: str | None = None
    telegram_id: int | str | None = None
    email: str | None = None


class OrgBody(BaseModel):
    name: str = Field(default="", max_length=120)


class RedeemBody(BaseModel):
    code: str


class RoleBody(BaseModel):
    key: str = Field(max_length=40)
    name: str = Field(default="", max_length=80)
    perms: list[str] = Field(default_factory=list)


class InviteBody(BaseModel):
    role_key: str = Field(max_length=40)


def create_app(
    db_path: Path | str | None = None,
    *,
    bundle: Any = None,
    backend: str | None = None,
    pg_dsn: str | None = None,
    secure_cookies: bool | None = None,
    serve_site: bool = True,
    sync_actions_queue: Any = None,
) -> FastAPI:
    """Фабрика приложения.

    Без аргументов бэкенд берётся из ``SHIELD_STORE``:

    * ``sqlite`` (по умолчанию) — демо на ``data/bot.db`` через ``web/db_api.py``;
    * ``pg`` (+``SHIELD_PG_DSN``) — режим контракта: все эндпоинты идут через
      ``StoreBundle`` (``web/api_bundle.py``), SQLite-ветка ниже не выполняется.

    ``bundle`` — готовый ``StoreBundle`` (тесты, скрипты): включает режим
    контракта независимо от ``SHIELD_STORE``. ``secure_cookies`` по умолчанию
    берётся из ``SHIELD_COOKIE_SECURE`` (флаг ``Secure`` у cookie сессии).
    ``sync_actions_queue`` передаёт только сборка с запущенным воркером.
    Штатный запуск не включает удаление автоматически.
    """
    resolved = Path(db_path) if db_path is not None else db_api.default_db_path()
    resolved = resolved.resolve()
    chosen = resolve_backend(bundle.backend if bundle is not None else backend)
    if sync_actions_queue is not None and chosen != "pg":
        raise ValueError("Website deletion requires PostgreSQL")
    contract_mode = bundle is not None or chosen == "pg"
    secure = _flag_from_env("SHIELD_COOKIE_SECURE") if secure_cookies is None else secure_cookies
    app = FastAPI(
        title="Щит-Контур API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_make_lifespan(
            backend=chosen,
            pg_dsn=pg_dsn or None,
            pool_size=_pool_size_from_env(),
        ),
    )
    app.state.bundle = bundle
    app.state.owned_bundle = False
    app.state.backend = getattr(bundle, "backend", None) or chosen
    app.state.db_path = str(resolved)
    app.state.secure_cookies = bool(secure)
    app.state.csrf_required = _flag_from_env("SHIELD_CSRF")

    def _probe() -> Any:
        """Объект для ``/api/ready``: бандл, а в демо — файл SQLite."""
        if app.state.bundle is not None:
            return app.state.bundle
        return LegacyProbe(resolved)

    install_runtime(
        app,
        secure=bool(secure),
        probe=_probe,
        csrf=app.state.csrf_required,
        allowed_origins=_allowed_origins_from_env(),
        csrf_paths=CSRF_ISSUE_PATHS,
    )

    if contract_mode:
        # Режим контракта: единый набор роутов поверх StoreBundle.
        from web.api_bundle import bundle_router

        app.include_router(bundle_router(secure=bool(secure)))
        if chosen == "pg":
            from web.actions_api import actions_router, set_sync_actions_queue

            set_sync_actions_queue(app, sync_actions_queue)
            app.include_router(actions_router())
        if serve_site:
            app.mount(
                "/", SiteFiles(directory=SITE_DIR, html=True, db_path=None), name="site"
            )
        return app

    app.include_router(message_feed_router(resolved))
    app.include_router(feed_actions_router(resolved))

    async def _fetch(call: Any) -> Any:
        """Открыть read-only соединение, выполнить запрос, закрыть."""
        if not resolved.exists():
            raise HTTPException(status_code=503, detail="база данных не найдена: data/bot.db")
        try:
            async with db_api.open_db(resolved) as conn:
                return await call(conn)
        except sqlite3.Error as exc:  # схема не мигрирована / битый файл
            raise HTTPException(status_code=503, detail=f"база данных недоступна: {exc}") from exc

    # --- Сессия портала ----------------------------------------------------

    def session_token(request: Request) -> str | None:
        return request.cookies.get(SESSION_COOKIE)

    async def _session(conn: Any, request: Request) -> dict[str, Any] | None:
        return await portal.resolve_session(conn, session_token(request) or "")

    async def _require_session(conn: Any, request: Request) -> dict[str, Any]:
        session = await _session(conn, request)
        if session is None:
            raise HTTPException(status_code=401, detail="нужен вход на сайт")
        return session

    async def _permissions(conn: Any, session: dict[str, Any]) -> list[str]:
        org_id = session.get("active_org_id")
        if org_id is None:
            return []
        return await portal.member_permissions(conn, int(org_id), session["telegram_id"])

    async def _read_scope(conn: Any, request: Request, permission: str) -> tuple[int | None, bool]:
        """Только активная организация; без неё сессия видит пустые наборы."""
        session = await _require_session(conn, request)
        org_id = session.get("active_org_id")
        if org_id is None:
            # Аккаунт без организации: пустые данные вместо ошибки —
            # сайт покажет «ещё не привязано ни одного чата».
            return 0, True
        perms = await _permissions(conn, session)
        if permission not in perms:
            raise HTTPException(status_code=403, detail="недостаточно прав")
        return int(org_id), True

    async def _me_payload(conn: Any, session: dict[str, Any]) -> dict[str, Any]:
        telegram_id = int(session["telegram_id"])
        orgs = await portal.list_orgs(conn, telegram_id)
        active_org_id = session.get("active_org_id")
        if active_org_id is not None and not any(org["id"] == int(active_org_id) for org in orgs):
            active_org_id = None
        role_key = None
        permissions: list[str] = []
        if active_org_id is not None:
            role_key = await portal.get_membership(conn, int(active_org_id), telegram_id)
            permissions = await portal.member_permissions(conn, int(active_org_id), telegram_id)
        return {
            "authenticated": True,
            "telegram_id": telegram_id,
            # Почта показывается только в своём кабинете; у старых аккаунтов
            # её нет — клиент подставляет «—».
            "email": await portal.get_account_email(conn, telegram_id),
            "display_name": (await portal.get_profile(conn, telegram_id) or {}).get(
                "display_name"
            ),
            "avatar_url": (
                AVATAR_URL if await cached_avatar(conn, telegram_id, metadata_only=True) else None
            ),
            "orgs": orgs,
            "active_org_id": active_org_id,
            "role_key": role_key,
            "permissions": permissions,
            "capabilities": {
                "message_feed": portal.PERM_MODERATE in permissions,
                "message_feed_actions": portal.PERM_MODERATE in permissions,
            },
        }

    # --- Здоровье ----------------------------------------------------------

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        data = await _fetch(db_api.get_health)
        return {**data, "database": str(resolved)}

    # --- Аккаунт и сессии --------------------------------------------------

    @app.post("/api/auth/register")
    async def register(body: RegisterBody, response: Response) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            try:
                email = portal.normalize_email(body.email)
                await portal.register_account(conn, body.telegram_id, email, body.password)
                orgs = await portal.list_orgs(conn, body.telegram_id)
                token = await portal.create_session(
                    conn,
                    body.telegram_id,
                    active_org_id=orgs[-1]["id"] if orgs else None,
                )
            except portal.PortalError as exc:
                status = 409 if exc.code in {"account_exists", "email_exists"} else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        set_session_cookie(
            response,
            token,
            secure=app.state.secure_cookies,
            max_age=portal.SESSION_TTL,
        )
        return {"authenticated": True, "telegram_id": body.telegram_id, "email": email}

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            try:
                identifier = portal.login_identifier(body.login, body.telegram_id, body.email)
                telegram_id = await portal.authenticate(conn, identifier, body.password)
            except portal.PortalError as exc:
                status = 400 if exc.code == "bad_login" else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            old = session_token(request)
            if old:
                await portal.destroy_session(conn, old)
            orgs = await portal.list_orgs(conn, telegram_id)
            token = await portal.create_session(
                conn, telegram_id, active_org_id=orgs[-1]["id"] if orgs else None
            )
            session = await portal.resolve_session(conn, token)
            assert session is not None
            payload = await _me_payload(conn, session)
        set_session_cookie(
            response,
            token,
            secure=app.state.secure_cookies,
            max_age=portal.SESSION_TTL,
        )
        return payload

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        token = session_token(request)
        if token:
            async with db_api.open_db_rw(resolved) as conn:
                await portal.destroy_session(conn, token)
        clear_session_cookie(response)
        return {"authenticated": False}

    @app.get("/api/auth/me")
    async def me(request: Request, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        async with db_api.open_db_rw(resolved) as conn:
            session = await _session(conn, request)
            if session is None:
                return {"authenticated": False, "telegram_id": None, "email": None, "orgs": []}
            return await _me_payload(conn, session)

    @app.get(AVATAR_URL)
    async def avatar(request: Request) -> Response:
        if not resolved.is_file():
            raise HTTPException(status_code=503, detail="база данных не найдена: data/bot.db")
        async with db_api.open_db(resolved) as conn:
            session = await _require_session(conn, request)
            photo = await cached_avatar(conn, int(session["telegram_id"]))
        headers = {"Cache-Control": "private, no-store"}
        if not isinstance(photo, bytes):
            return Response(status_code=204, headers=headers)
        return Response(photo, media_type="image/jpeg", headers=headers)

    @app.post("/api/auth/redeem")
    async def redeem(body: RedeemBody, request: Request) -> dict[str, Any]:
        """Погасить код подключения или приглашения и войти в организацию."""
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            try:
                result = await portal.redeem_code(conn, body.code, session["telegram_id"])
            except portal.PortalError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            await portal.select_org(
                conn,
                session["token"],
                int(result["org"]["id"]),
                session["telegram_id"],
            )
            session = await portal.resolve_session(conn, session["token"])
            assert session is not None
            return {**await _me_payload(conn, session), "redeemed": result}

    # --- Организации, роли, участники --------------------------------------

    @app.get("/api/orgs")
    async def orgs(request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            items = await portal.list_orgs(conn, session["telegram_id"])
        return {"total": len(items), "items": items}

    @app.post("/api/orgs")
    async def create_org(body: OrgBody, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            try:
                org = await portal.create_org(conn, session["telegram_id"], body.name)
            except portal.PortalError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            await portal.select_org(conn, session["token"], int(org["id"]), session["telegram_id"])
        return {**org, "active": True}

    @app.patch("/api/orgs/{org_id}")
    async def rename_org(org_id: int, body: OrgBody, request: Request) -> dict[str, Any]:
        """Переименовать организацию: владелец или право ``settings``."""
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            try:
                org = await portal.rename_org(
                    conn, org_id, session["telegram_id"], body.name
                )
            except portal.PortalError as exc:
                status = 403 if exc.code == "forbidden" else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        return org

    @app.post("/api/orgs/{org_id}/select")
    async def select_org(org_id: int, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            try:
                await portal.select_org(conn, session["token"], org_id, session["telegram_id"])
            except portal.PortalError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            session = await portal.resolve_session(conn, session["token"])
            assert session is not None
            return await _me_payload(conn, session)

    async def _require_member(conn: Any, request: Request, org_id: int) -> dict[str, Any]:
        session = await _require_session(conn, request)
        if await portal.get_membership(conn, org_id, session["telegram_id"]) is None:
            raise HTTPException(status_code=403, detail="нет доступа к организации")
        return session

    @app.get("/api/orgs/{org_id}/members")
    async def members(org_id: int, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_member(conn, request, org_id)
            try:
                await portal.ensure_permission(
                    conn, org_id, session["telegram_id"], portal.PERM_MEMBERS
                )
            except portal.PortalError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            items = await portal.members(conn, org_id)
        return {"total": len(items), "items": items}

    @app.get("/api/orgs/{org_id}/roles")
    async def roles(org_id: int, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            await _require_member(conn, request, org_id)
            items = await portal.list_roles(conn, org_id)
            presets = [
                {"key": key, "name": portal.PRESETS[key]["name"]} for key in portal.PRESET_ORDER
            ]
        return {
            "total": len(items),
            "items": items,
            "permissions": list(portal.ALL_PERMS),
            "presets": presets,
        }

    @app.post("/api/orgs/{org_id}/roles")
    async def create_role(org_id: int, body: RoleBody, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_member(conn, request, org_id)
            try:
                role = await portal.create_role(
                    conn,
                    org_id,
                    session["telegram_id"],
                    body.key,
                    body.name,
                    body.perms,
                )
            except portal.PortalError as exc:
                status = 403 if exc.code == "forbidden" else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        return role

    @app.post("/api/orgs/{org_id}/invite-codes")
    async def invite_code(org_id: int, body: InviteBody, request: Request) -> dict[str, Any]:
        """Код входа в эту организацию с выбранной ролью (для человека с аккаунтом)."""
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_member(conn, request, org_id)
            try:
                code = await portal.create_invite_code(
                    conn, org_id, session["telegram_id"], body.role_key
                )
            except portal.PortalError as exc:
                status = 403 if exc.code == "forbidden" else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        return code

    @app.get("/api/orgs/{org_id}/chats")
    async def org_chats(org_id: int, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            await _require_member(conn, request, org_id)
        items = await _fetch(lambda conn: db_api.list_chats(conn, org_id=org_id))
        return {"total": len(items), "items": items}

    # --- Чтение для дашборда (org-скоупинг по сессии) ----------------------

    @app.get("/api/chats")
    async def chats(request: Request) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["chats"])
            items = await db_api.list_chats(conn, org_id=org_id if scoped else None)
            return {"total": len(items), "items": items}

        return await _fetch(call)

    @app.get("/api/chats/{chat_id}")
    async def chat_detail(chat_id: int, request: Request) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["chats"])
            chat = await db_api.get_chat(conn, chat_id, org_id=org_id if scoped else None)
            if chat is None:
                raise HTTPException(status_code=404, detail="чат не найден")
            return chat

        return await _fetch(call)

    @app.get("/api/events")
    async def events(
        request: Request,
        chat_id: int | None = None,
        verdict: str | None = Query(default=None, pattern="^(allow|review|block)$"),
        rule_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        after: str | None = None,
    ) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["events"])
            data = await db_api.list_events(
                conn,
                chat_id=chat_id,
                verdict=verdict,
                rule_id=rule_id,
                limit=limit,
                offset=offset,
                after=after,
                org_id=org_id if scoped else None,
            )
            return events_view(data)

        return await _fetch(call)

    @app.get("/api/quarantine")
    async def quarantine(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        after: str | None = None,
    ):
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["quarantine"])
            data = await db_api.list_quarantine(
                conn,
                limit=limit,
                offset=offset,
                after=after,
                org_id=org_id if scoped else None,
            )
            return events_view(data)

        return await _fetch(call)

    @app.get("/api/dashboard")
    async def dashboard(request: Request, days: int = Query(default=14, ge=1, le=90)):
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["dashboard"])
            data = await db_api.dashboard_stats(conn, days=days, org_id=org_id if scoped else None)
            data["scoped"] = scoped
            return data

        return await _fetch(call)

    @app.get("/api/rules")
    async def rules(request: Request, chat_id: int | None = None) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["rules"])
            data = await db_api.list_rules(conn, chat_id=chat_id, org_id=org_id if scoped else None)
            return rules_view(data)

        return await _fetch(call)

    @app.get("/api/graph")
    async def graph(
        request: Request,
        chat_id: int | None = None,
        limit: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["graph"])
            data = await db_api.link_graph(
                conn,
                chat_id=chat_id,
                limit=limit,
                org_id=org_id if scoped else None,
            )
            return graph_view(data)

        return await _fetch(call)

    @app.get("/api/users")
    async def users(
        request: Request,
        chat_id: int | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
        after: str | None = None,
    ) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["users"])
            return await db_api.list_users(
                conn,
                chat_id=chat_id,
                limit=limit,
                after=after,
                org_id=org_id if scoped else None,
            )

        return await _fetch(call)

    @app.get("/api/punishments")
    async def punishments(
        request: Request,
        chat_id: int | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        after: str | None = None,
    ) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id, scoped = await _read_scope(conn, request, READ_PERMISSIONS["punishments"])
            return await db_api.list_punishments(
                conn,
                chat_id=chat_id,
                limit=limit,
                after=after,
                org_id=org_id if scoped else None,
            )

        return await _fetch(call)

    # Статику монтируем последней: маршруты /api/* имеют приоритет.
    app.mount("/", SiteFiles(directory=SITE_DIR, html=True, db_path=resolved), name="site")
    return app


app = create_app()
