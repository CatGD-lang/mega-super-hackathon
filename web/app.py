"""Веб-дашборд Phylax Chat Manager: статика сайта + API над ``data/bot.db``.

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
import time
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Any, Literal

import anyio
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictInt
from starlette.datastructures import Headers
from starlette.staticfiles import NotModifiedResponse

from app.db.factory import create_store, resolve_backend
from app.services import branding, portal, portal_identity
from app.services.profile_avatar import AVATAR_URL, MAX_AGE_SECONDS, cached_avatar
from web import db_api
from web.feed_actions import feed_actions_router
from web.message_feed import VkFeedGrants, message_feed_router
from web.moderation_view import events_view, graph_view, rules_view
from web.runtime import LegacyProbe
from web.runtime import install as install_runtime
from web.security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    PortalAttempts,
    clear_session_cookie,
    csrf_verify,
    origin_allowed,
    set_session_cookie,
)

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
    telegram_id: StrictInt | str | None = None
    email: str
    password: str = Field(max_length=1024, repr=False)
    platform: Literal["telegram", "vk"] = "telegram"
    user_id: StrictInt | str | None = None
    code: str | None = Field(default=None, max_length=128, repr=False)


class LoginBody(BaseModel):
    """Вход: ``login`` (Telegram ID или email) — новый клиент.

    Старые клиенты шлют ``telegram_id``, часть — ``email``. Все три поля
    необязательны на уровне модели, выбор и проверка — в
    ``portal.login_identifier`` (нет идентификатора -> 400 ``bad_login``).
    """

    password: str = Field(max_length=1024, repr=False)
    login: str | None = None
    telegram_id: int | str | None = None
    email: str | None = None
    platform: Literal["telegram", "vk"] | None = None


class OrgBody(BaseModel):
    name: str = Field(default="", max_length=120)


class RedeemBody(BaseModel):
    code: str = Field(max_length=128, repr=False)


class LinkIdentityBody(BaseModel):
    platform: Literal["telegram", "vk"]
    user_id: StrictInt | str
    code: str = Field(max_length=32, repr=False)
    password: str = Field(max_length=1024, repr=False)


async def _avatar(conn: Any, platform: str, user_id: int, *, metadata_only=False):
    if platform == "telegram":
        return await cached_avatar(conn, user_id, metadata_only=metadata_only)
    column = "1" if metadata_only else "photo"
    async with conn.execute(
        f"SELECT {column} FROM portal_avatars WHERE platform='vk' AND telegram_id=? "
        "AND photo IS NOT NULL AND checked_at>?",
        (user_id, int(time.time()) - MAX_AGE_SECONDS),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None else (True if metadata_only else bytes(row[0]))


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
    vk_feed_grants: VkFeedGrants | None = None,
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
    ``vk_feed_grants`` задаёт только доверенная SQLite-сборка для чатов с отдельно
    разрешёнными эффектами VK-воркера; штатный запуск не выдаёт VK grants.
    """
    resolved = Path(db_path) if db_path is not None else db_api.default_db_path()
    resolved = resolved.resolve()
    chosen = resolve_backend(bundle.backend if bundle is not None else backend)
    if sync_actions_queue is not None and chosen != "pg":
        raise ValueError("Website deletion requires PostgreSQL")
    contract_mode = bundle is not None or chosen == "pg"
    secure = _flag_from_env("SHIELD_COOKIE_SECURE") if secure_cookies is None else secure_cookies
    app = FastAPI(
        title=f"{branding.DEFAULT_NAME} API",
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
    app.state.csrf_required = _flag_from_env("SHIELD_CSRF") or (bool(secure) and not contract_mode)

    async def _sqlite_ready() -> bool:
        if not resolved.is_file():
            return False
        try:
            async with db_api.open_db(resolved) as conn:
                # Exercise the schema the inline routes use, not the VK runtime.
                for sql in (
                    "SELECT platform, org_id FROM chats LIMIT 0",
                    "SELECT platform, active_org_id FROM portal_sessions LIMIT 0",
                    "SELECT account_platform, account_id FROM portal_identity_links LIMIT 0",
                    "SELECT digest, expires_at FROM portal_identity_codes LIMIT 0",
                    "SELECT platform, org_id FROM message_feed LIMIT 0",
                    "SELECT platform, bot_id FROM feed_actions LIMIT 0",
                    "SELECT bot_id, chat_id, org_id, epoch, delete_for_all, pin FROM vk_feed_grants LIMIT 0",
                    "SELECT last_live_poll_at FROM vk_poll_cursor LIMIT 0",
                ):
                    async with conn.execute(sql):
                        pass
        except sqlite3.Error:
            return False
        return True

    def _probe() -> Any:
        """Объект для ``/api/ready``: бандл, а в демо — файл SQLite."""
        if app.state.bundle is not None:
            return app.state.bundle
        return LegacyProbe(resolved, check=_sqlite_ready)

    install_runtime(
        app,
        secure=bool(secure),
        probe=_probe,
        csrf=app.state.csrf_required,
        require_origin=bool(secure) and not contract_mode,
        allowed_origins=_allowed_origins_from_env(),
        csrf_paths=CSRF_ISSUE_PATHS,
        metrics_token="" if contract_mode else os.getenv("SHIELD_WEB_METRICS_TOKEN", "").strip(),
        private_api=not contract_mode,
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

    app.include_router(message_feed_router(resolved, vk_grants=vk_feed_grants))
    app.include_router(feed_actions_router(resolved, vk_grants=vk_feed_grants))
    attempts = PortalAttempts()

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        if request.url.path.startswith("/api/auth/"):
            # A missing field can attach the entire body as the invalid input.
            return JSONResponse({"detail": [
                {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
            ]}, status_code=422, headers={"Cache-Control": "no-store"})
        return await request_validation_exception_handler(request, exc)

    def _limit(*checks: tuple[int, str]) -> None:
        if not attempts.allow(*checks):
            raise HTTPException(429, "слишком много попыток", headers={
                "Retry-After": str(PortalAttempts.WINDOW), "Cache-Control": "no-store",
            })

    def _ip(request: Request) -> str:
        # Forwarded headers are only interpreted by the ASGI server for trusted proxies.
        return request.client.host if request.client else "unknown"

    async def _fetch(call: Any) -> Any:
        """Открыть read-only соединение, выполнить запрос, закрыть."""
        if not resolved.exists():
            raise HTTPException(status_code=503, detail="база данных не найдена: data/bot.db")
        try:
            async with db_api.open_db(resolved) as conn:
                # Authorization and projection must see the same membership and chat binding.
                await conn.execute("BEGIN")
                return await call(conn)
        except sqlite3.Error as exc:  # схема не мигрирована / битый файл
            raise HTTPException(status_code=503, detail="база данных недоступна") from exc

    # --- Сессия портала ----------------------------------------------------

    def session_token(request: Request) -> str | None:
        return request.cookies.get(SESSION_COOKIE)

    async def _session(conn: Any, request: Request) -> dict[str, Any] | None:
        return await portal.resolve_session(conn, session_token(request) or "", platform=None)

    async def _require_session(conn: Any, request: Request) -> dict[str, Any]:
        session = await _session(conn, request)
        if session is None:
            raise HTTPException(status_code=401, detail="нужен вход на сайт")
        return session

    async def _permissions(conn: Any, session: dict[str, Any]) -> list[str]:
        org_id = session.get("active_org_id")
        if org_id is None:
            return []
        return await portal.member_permissions(
            conn, int(org_id), session["telegram_id"], platform=session["platform"],
        )

    async def _read_access(
        conn: Any, request: Request, permission: str,
    ) -> tuple[int, list[str]]:
        """Только активная организация; без неё сессия видит пустые наборы."""
        session = await _require_session(conn, request)
        org_id = session.get("active_org_id")
        if org_id is None:
            # Аккаунт без организации: пустые данные вместо ошибки —
            # сайт покажет «ещё не привязано ни одного чата».
            return 0, []
        perms = await _permissions(conn, session)
        if permission not in perms:
            raise HTTPException(status_code=403, detail="недостаточно прав")
        return int(org_id), perms

    async def _read_scope(conn: Any, request: Request, permission: str) -> int:
        org_id, _ = await _read_access(conn, request, permission)
        return org_id

    async def _me_payload(conn: Any, session: dict[str, Any]) -> dict[str, Any]:
        user_id, platform = session["telegram_id"], session["platform"]
        orgs = await portal.list_orgs(conn, user_id, platform=platform)
        active_org_id = session.get("active_org_id")
        if active_org_id is not None and not any(org["id"] == int(active_org_id) for org in orgs):
            active_org_id = None
        role_key = None
        permissions: list[str] = []
        if active_org_id is not None:
            role_key = await portal.get_membership(conn, int(active_org_id), user_id,
                                                   platform=platform)
            permissions = await _permissions(conn, session)
        return {
            "authenticated": True,
            "platform": platform,
            "user_id": user_id if user_id <= 2**53 - 1 else str(user_id),
            "telegram_id": user_id,
            # Почта показывается только в своём кабинете; у старых аккаунтов
            # её нет — клиент подставляет «—».
            "email": await portal.get_account_email(conn, user_id, platform=platform),
            "login_identities": await portal_identity.identities(conn, platform, user_id),
            "display_name": (await portal.get_profile(conn, user_id, platform=platform) or {}).get(
                "display_name"
            ),
            "avatar_url": (
                AVATAR_URL if await _avatar(conn, platform, user_id, metadata_only=True) else None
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
        return {**data, "database": "data/bot.db"}

    # --- Аккаунт и сессии --------------------------------------------------

    @app.post("/api/auth/register")
    async def register(body: RegisterBody, request: Request, response: Response) -> dict[str, Any]:
        platform = body.platform
        code = (body.code or "").strip().upper()
        try:
            raw_id = body.telegram_id if body.user_id is None else body.user_id
            user_id = portal.normalize_telegram_id(raw_id)
            if user_id >= (2_000_000_000 if platform == "vk" else 2**63):
                raise ValueError
            if body.user_id is not None:
                if platform != "vk":
                    raise ValueError
                if (body.telegram_id is not None
                        and portal.normalize_telegram_id(body.telegram_id) != user_id):
                    raise ValueError
        except (ValueError, portal.PortalError) as exc:
            raise HTTPException(400, "некорректный ID пользователя") from exc
        limits = [(24, f"register:ip:{_ip(request)}"), (6, f"register:{platform}:{user_id}")]
        if platform == "vk" and code:
            limits.append((6, f"portal:code:{code}"))
        _limit(*limits)
        async with db_api.open_db_rw(resolved) as conn:
            try:
                email = portal.normalize_email(body.email)
                if platform == "vk":
                    if not code:
                        raise portal.PortalError("code_required", "нужен адресный код из лички VK")
                    token = await portal.register_vk_account(
                        conn, user_id, email, body.password, code,
                    )
                else:
                    await portal.register_account(conn, user_id, email, body.password)
                    orgs = await portal.list_orgs(conn, user_id)
                    token = await portal.create_session(
                        conn, user_id, active_org_id=orgs[-1]["id"] if orgs else None,
                    )
            except portal.PortalError as exc:
                status = 409 if exc.code in {"account_exists", "email_exists"} else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            if old := session_token(request):
                await portal.destroy_session(conn, old, platform=None)
        response.headers["Cache-Control"] = "no-store"
        set_session_cookie(
            response,
            token,
            secure=app.state.secure_cookies,
            max_age=portal.SESSION_TTL,
        )
        payload = {"authenticated": True, "telegram_id": user_id, "email": email}
        if platform == "vk":
            payload.update(platform=platform, user_id=user_id)
        return payload

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        _limit((48, f"login:ip:{_ip(request)}"))
        async with db_api.open_db_rw(resolved) as conn:
            try:
                identifier = portal.login_identifier(body.login, body.telegram_id, body.email)
                platform = body.platform
                if isinstance(identifier, str) and identifier.lower().startswith("vk:"):
                    if platform == "telegram" or "@" in identifier:
                        raise portal.PortalError("bad_login", "некорректный VK ID")
                    platform, identifier = "vk", identifier[3:].strip()
                if isinstance(identifier, str) and portal.looks_like_email(identifier):
                    try:
                        email = portal.normalize_email(identifier)
                    except portal.PortalError as exc:
                        raise portal.PortalError(
                            "bad_credentials", "неверный id или пароль",
                        ) from exc
                    async with conn.execute(
                        "SELECT platform, telegram_id FROM portal_accounts WHERE lower(email) = ?",
                        (email,),
                    ) as cur:
                        account = await cur.fetchone()
                    if account is None or (
                        platform is not None and platform != account["platform"]
                    ):
                        raise portal.PortalError("bad_credentials", "неверный id или пароль")
                    platform, identifier = account["platform"], account["telegram_id"]
                platform = platform or "telegram"
                user_id = await portal.resolve_login(conn, identifier, platform=platform)
                if user_id >= 2**63:
                    raise portal.PortalError("bad_credentials", "неверный id или пароль")
                _limit((12, f"login:{platform}:{user_id}"))
                if linked := await portal_identity.account_for_alias(conn, platform, user_id):
                    platform, user_id = linked
                    # The alias and the primary ID share the same password and attempt budget.
                    _limit((12, f"login:{platform}:{user_id}"))
                await portal.authenticate(conn, user_id, body.password, platform=platform)
            except portal.PortalError as exc:
                status = 400 if exc.code == "bad_login" else 401
                raise HTTPException(status_code=status, detail=str(exc)) from exc
            old = session_token(request)
            if old:
                await portal.destroy_session(conn, old, platform=None)
            orgs = await portal.list_orgs(conn, user_id, platform=platform)
            token = await portal.create_session(
                conn, user_id, active_org_id=orgs[-1]["id"] if orgs else None, platform=platform,
            )
            session = await portal.resolve_session(conn, token, platform=None)
            assert session is not None
            payload = await _me_payload(conn, session)
        response.headers["Cache-Control"] = "no-store"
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
                await portal.destroy_session(conn, token, platform=None)
        clear_session_cookie(response)
        response.headers["Cache-Control"] = "no-store"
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
            photo = await _avatar(conn, session["platform"], session["telegram_id"])
        headers = {"Cache-Control": "private, no-store"}
        if not isinstance(photo, bytes):
            return Response(status_code=204, headers=headers)
        return Response(photo, media_type="image/jpeg", headers=headers)

    @app.post("/api/auth/link-identity")
    async def link_identity(
        body: LinkIdentityBody, request: Request, response: Response,
    ) -> dict[str, Any]:
        if not origin_allowed(request.headers.get("origin"), None, allowed={str(request.base_url)}):
            raise HTTPException(403, "недопустимый Origin")
        if not csrf_verify(request.cookies.get(CSRF_COOKIE), request.headers.get(CSRF_HEADER)):
            raise HTTPException(403, "нужен CSRF-токен")
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            _limit((20, f"link:ip:{_ip(request)}"),
                   (8, f"link:{session['platform']}:{session['telegram_id']}"))
            try:
                linked = await portal_identity.link(
                    conn, session["token"], body.platform, body.user_id, body.code, body.password,
                )
            except portal.PortalError as exc:
                status = {"session_expired": 401, "identity_conflict": 409}.get(exc.code, 400)
                raise HTTPException(status, str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return {"login_identities": linked}

    @app.post("/api/auth/redeem")
    async def redeem(body: RedeemBody, request: Request, response: Response) -> dict[str, Any]:
        """Погасить код подключения или приглашения и войти в организацию."""
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            user_id, platform = session["telegram_id"], session["platform"]
            code = body.code.strip().upper()
            _limit((24, f"redeem:ip:{_ip(request)}"), (6, f"redeem:{platform}:{user_id}"),
                   (6, f"portal:code:{code}"))
            try:
                result = await portal.redeem_code(conn, code, user_id, platform=platform)
                await portal.select_org(conn, session["token"], int(result["org"]["id"]),
                                        user_id, platform=platform)
            except portal.PortalError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            session = await _require_session(conn, request)
            response.headers["Cache-Control"] = "no-store"
            return {**await _me_payload(conn, session), "redeemed": result}

    # --- Организации, роли, участники --------------------------------------

    @app.get("/api/orgs")
    async def orgs(request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            items = await portal.list_orgs(
                conn, session["telegram_id"], platform=session["platform"],
            )
        return {"total": len(items), "items": items}

    @app.post("/api/orgs")
    async def create_org(body: OrgBody, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            user_id, platform = session["telegram_id"], session["platform"]
            try:
                org = await portal.create_org(conn, user_id, body.name, platform=platform)
                await portal.select_org(conn, session["token"], int(org["id"]), user_id,
                                        platform=platform)
            except portal.PortalError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {**org, "active": True}

    @app.patch("/api/orgs/{org_id}")
    async def rename_org(org_id: int, body: OrgBody, request: Request) -> dict[str, Any]:
        """Переименовать организацию: владелец или право ``settings``."""
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_session(conn, request)
            try:
                org = await portal.rename_org(
                    conn, org_id, session["telegram_id"], body.name, platform=session["platform"],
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
                await portal.select_org(conn, session["token"], org_id, session["telegram_id"],
                                        platform=session["platform"])
            except portal.PortalError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            session = await _require_session(conn, request)
            return await _me_payload(conn, session)

    async def _require_member(conn: Any, request: Request, org_id: int) -> dict[str, Any]:
        session = await _require_session(conn, request)
        if await portal.get_membership(conn, org_id, session["telegram_id"],
                                       platform=session["platform"]) is None:
            raise HTTPException(status_code=403, detail="нет доступа к организации")
        return session

    @app.get("/api/orgs/{org_id}/members")
    async def members(org_id: int, request: Request) -> dict[str, Any]:
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_member(conn, request, org_id)
            try:
                await portal.ensure_permission(
                    conn, org_id, session["telegram_id"], portal.PERM_MEMBERS,
                    platform=session["platform"],
                )
            except portal.PortalError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            items = await portal.members(conn, org_id, include_platform=True)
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
                    platform=session["platform"],
                )
            except portal.PortalError as exc:
                status = 403 if exc.code == "forbidden" else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        return role

    @app.post("/api/orgs/{org_id}/invite-codes")
    async def invite_code(
        org_id: int, body: InviteBody, request: Request, response: Response,
    ) -> dict[str, Any]:
        """Код входа в эту организацию с выбранной ролью (для человека с аккаунтом)."""
        async with db_api.open_db_rw(resolved) as conn:
            session = await _require_member(conn, request, org_id)
            try:
                code = await portal.create_invite_code(
                    conn, org_id, session["telegram_id"], body.role_key,
                    platform=session["platform"],
                )
            except portal.PortalError as exc:
                status = 403 if exc.code == "forbidden" else 400
                raise HTTPException(status_code=status, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return code

    @app.get("/api/orgs/{org_id}/chats")
    async def org_chats(org_id: int, request: Request) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            await _require_member(conn, request, org_id)
            items = await db_api.list_chats(conn, org_id=org_id)
            return {"total": len(items), "items": items}

        return await _fetch(call)

    # --- Чтение для дашборда (org-скоупинг по сессии) ----------------------

    @app.get("/api/chats")
    async def chats(request: Request) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["chats"])
            items = await db_api.list_chats(conn, org_id=org_id)
            return {"total": len(items), "items": items}

        return await _fetch(call)

    @app.get("/api/chats/{chat_id}")
    async def chat_detail(chat_id: int, request: Request) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["chats"])
            chat = await db_api.get_chat(conn, chat_id, org_id=org_id)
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
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["events"])
            data = await db_api.list_events(
                conn,
                chat_id=chat_id,
                verdict=verdict,
                rule_id=rule_id,
                limit=limit,
                offset=offset,
                after=after,
                org_id=org_id,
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
            org_id, perms = await _read_access(conn, request, READ_PERMISSIONS["quarantine"])
            data = await db_api.list_quarantine(
                conn,
                limit=limit,
                offset=offset,
                after=after,
                org_id=org_id,
                can_moderate=portal.PERM_MODERATE in perms,
            )
            return events_view(data)

        return await _fetch(call)

    @app.get("/api/dashboard")
    async def dashboard(request: Request, days: int = Query(default=14, ge=1, le=90)):
        async def call(conn: Any) -> dict[str, Any]:
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["dashboard"])
            data = await db_api.dashboard_stats(conn, days=days, org_id=org_id)
            data["scoped"] = True
            return data

        return await _fetch(call)

    @app.get("/api/rules")
    async def rules(request: Request, chat_id: int | None = None) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["rules"])
            data = await db_api.list_rules(conn, chat_id=chat_id, org_id=org_id)
            return rules_view(data)

        return await _fetch(call)

    @app.get("/api/graph")
    async def graph(
        request: Request,
        chat_id: int | None = None,
        limit: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        async def call(conn: Any) -> dict[str, Any]:
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["graph"])
            data = await db_api.link_graph(
                conn,
                chat_id=chat_id,
                limit=limit,
                org_id=org_id,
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
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["users"])
            return await db_api.list_users(
                conn,
                chat_id=chat_id,
                limit=limit,
                after=after,
                org_id=org_id,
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
            org_id = await _read_scope(conn, request, READ_PERMISSIONS["punishments"])
            return await db_api.list_punishments(
                conn,
                chat_id=chat_id,
                limit=limit,
                after=after,
                org_id=org_id,
            )

        return await _fetch(call)

    # Статику монтируем последней: маршруты /api/* имеют приоритет.
    if serve_site:
        app.mount("/", SiteFiles(directory=SITE_DIR, html=True, db_path=resolved), name="site")
    return app


app = create_app()
