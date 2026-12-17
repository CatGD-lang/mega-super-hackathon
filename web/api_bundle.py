"""HTTP-API дашборда Phylax Chat Manager поверх контракта ``StoreBundle``.

Второй путь к тем же данным, что у ``web/app.py``. Эталон работает напрямую
по SQLite через ``web/db_api.py``, а этот роутер трогает **только** замороженный
контракт ``app/db/contract/protocol.py`` (``store``/``portal``/``analytics`` из
``StoreBundle``). Поэтому один и тот же код обслуживает и демо (SQLite), и
PostgreSQL: переключение — один env, а не правка роутеров.

Правила, по которым живёт этот файл:

* пути, параметры, коды ответов и JSON-формы — как в ``web/app.py``; расхождения
  намеренные и минимальные: у списков появляется ``next_cursor`` (курсорная
  пагинация контракта), у ``/api/health`` — ``backend`` рядом с ``database``;
* здесь нет бизнес-логики и нет импорта ``web.db_api``: только адаптация
  контракта к HTTP, иначе смысл контракта теряется;
* ``portal.PortalError`` -> те же 409/403/400/401, что в эталоне;
* ``app.db.contract.errors.Unavailable`` (бэкенд лёг) -> 503 с понятным
  ``detail``, никогда 500;
* бандла нет в ``app.state.bundle`` -> 503 через ``web.deps.get_bundle``.

Скоупинг сессии повторяет ``_read_scope`` эталона один в один: гость без cookie
получает ``org_id=None`` (глобальный демо-обзор), сессия без активной
организации — ``org_id=0`` (пустые наборы вместо ошибки), сессия без нужного
права — 403, отсутствие сессии там, где она обязательна, — 401.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.db.contract.errors import Unavailable
from app.services import portal
from web.actions_api import QUEUE_STATE
from web.deps import get_bundle
from web.moderation_view import events_view, graph_view, rules_view
from web.security import CSRF_COOKIE, clear_session_cookie, csrf_issue, set_session_cookie

# Имя cookie сессии — совпадает с ``web.app.SESSION_COOKIE``/``web.security``.
SESSION_COOKIE = "portal_sid"

# Право, необходимое для чтения каждого эндпоинта дашборда (как в ``web/app.py``).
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

#: Текст 503, когда бэкенд (обычно PostgreSQL) не ответил.
UNAVAILABLE_DETAIL = "хранилище данных недоступно"

T = TypeVar("T")

#: Зависимость «взять бандл из ``app.state``» в форме ``Annotated``:
#: ``Depends(...)`` в значении по умолчанию запрещён правилом B008.
Bundle = Annotated[Any, Depends(get_bundle)]


# --- Тела запросов (поля и лимиты — как в эталоне) ---------------------------


class RegisterBody(BaseModel):
    telegram_id: int
    email: str
    password: str


class LoginBody(BaseModel):
    """Вход: ``login`` (Telegram ID или email) либо легаси ``telegram_id``/``email``."""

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


# --- Мелкие адаптеры ---------------------------------------------------------


async def _adapted(call: Awaitable[T]) -> T:
    """Выполнить вызов контракта, превратив ``Unavailable`` в 503.

    Контракт обещает, что драйверные исключения наружу не выходят, но
    недееспособный бэкенд — штатная ситуация (``SHIELD_STORE=pg`` при упавшей
    базе), и клиент должен увидеть 503, а не 500.
    """
    try:
        return await call
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail=UNAVAILABLE_DETAIL) from exc


def _token(request: Request) -> str | None:
    """Токен сессии портала из cookie (может отсутствовать)."""
    return request.cookies.get(SESSION_COOKIE)


async def _session(bundle: Any, request: Request) -> dict[str, Any] | None:
    """Сессия портала или ``None`` (просроченный/чужой токен — тоже ``None``)."""
    return await _adapted(bundle.portal.resolve_session(_token(request) or ""))


async def _require_session(bundle: Any, request: Request) -> dict[str, Any]:
    """Сессия обязательна: без неё — 401 ``нужен вход на сайт``."""
    session = await _session(bundle, request)
    if session is None:
        raise HTTPException(status_code=401, detail="нужен вход на сайт")
    return session


async def _permissions(bundle: Any, session: dict[str, Any]) -> list[str]:
    """Права участника активной организации (пусто, если организации нет)."""
    org_id = session.get("active_org_id")
    if org_id is None:
        return []
    return await _adapted(bundle.portal.member_permissions(int(org_id), session["telegram_id"]))


async def _read_scope(bundle: Any, request: Request, permission: str) -> tuple[int | None, bool]:
    """Только активная организация; без неё сессия видит пустые наборы."""
    session = await _require_session(bundle, request)
    org_id = session.get("active_org_id")
    if org_id is None:
        # Аккаунт без организации: пустые данные вместо ошибки —
        # сайт покажет «ещё не привязано ни одного чата».
        return 0, True
    perms = await _permissions(bundle, session)
    if permission not in perms:
        raise HTTPException(status_code=403, detail="недостаточно прав")
    return int(org_id), True


async def _me_payload(bundle: Any, session: dict[str, Any]) -> dict[str, Any]:
    """Профиль для ``/api/auth/me``: организации, активная, роль, права."""
    telegram_id = int(session["telegram_id"])
    orgs = await _adapted(bundle.portal.list_orgs(telegram_id))
    active_org_id = session.get("active_org_id")
    if active_org_id is not None and not any(org["id"] == int(active_org_id) for org in orgs):
        active_org_id = None
    role_key = None
    permissions: list[str] = []
    if active_org_id is not None:
        role_key = await _adapted(bundle.portal.get_membership(int(active_org_id), telegram_id))
        permissions = await _adapted(
            bundle.portal.member_permissions(int(active_org_id), telegram_id)
        )
    return {
        "authenticated": True,
        "telegram_id": telegram_id,
        # Почта аккаунта (``None`` у старых аккаунтов без неё).
        "email": await _adapted(bundle.portal.get_account_email(telegram_id)),
        "orgs": orgs,
        "active_org_id": active_org_id,
        "role_key": role_key,
        "permissions": permissions,
    }


def _offset_cursor(offset: int) -> str | None:
    """Курсор из ``offset``: эталон принимает ``offset``, контракт — ``cursor``.

    SQLite-бэкенд кодирует смещение как ``o:<n>``, поэтому старые клиенты
    (``?offset=100``) продолжают работать. Для ключевого (keyset) курсора
    PostgreSQL нужно передавать ``cursor`` из предыдущего ответа: ``offset`` —
    устаревший параметр, оставленный ради паритета с эталоном.
    """
    return f"o:{offset}" if offset else None


def _database_label(bundle: Any) -> str:
    """Безопасная подпись хранилища для ``/api/health`` (без DSN и паролей)."""
    return "postgresql" if str(getattr(bundle, "backend", "")) == "pg" else "sqlite"


def _cookie_secure(secure: bool | None) -> bool:
    """Ставить ли ``Secure`` на cookie сессии (настройка ``SHIELD_COOKIE_SECURE``)."""
    if secure is not None:
        return bool(secure)
    raw = (os.environ.get("SHIELD_COOKIE_SECURE") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _page(payload: dict[str, Any], *, count_key: str = "total") -> dict[str, Any]:
    """Списочный ответ в форме эталона плюс ``next_cursor`` контракта.

    Эталон отдаёт ``{"total", "items"}`` (у карантина — ``{"open", "items"}``),
    контракт — ``{"items", "next_cursor"}`` и best-effort ``total``. Курсор
    добавляем, счётчик при отсутствии считаем по странице: форма та же, но
    клиент получает возможность листать без ``offset``.
    """
    data = dict(payload)
    items = data.get("items") or []
    data["items"] = items
    data.setdefault(count_key, len(items))
    data.setdefault("next_cursor", None)
    return data


# --- Роутер ------------------------------------------------------------------


def bundle_router(*, secure: bool | None = None) -> APIRouter:
    """Собрать роутер со всем API дашборда поверх ``StoreBundle``.

    ``secure`` — ставить ли флаг ``Secure`` на cookie сессии; ``None`` означает
    «взять из настройки ``SHIELD_COOKIE_SECURE``» (по умолчанию выключено: так
    работает локальная отладка по HTTP). HSTS роутер не включает — это дело
    ``web.security.SecurityHeadersMiddleware`` приложения.
    """
    router = APIRouter()
    cookie_secure = _cookie_secure(secure)

    async def _require_member(bundle: Any, request: Request, org_id: int) -> dict[str, Any]:
        """Сессия плюс членство в организации: иначе 401/403 как в эталоне."""
        session = await _require_session(bundle, request)
        role = await _adapted(bundle.portal.get_membership(org_id, session["telegram_id"]))
        if role is None:
            raise HTTPException(status_code=403, detail="нет доступа к организации")
        return session

    # --- Здоровье ----------------------------------------------------------

    @router.get("/api/health")
    async def health(bundle: Bundle) -> dict[str, Any]:
        """Счётчики таблиц как в эталоне плюс подпись бэкенда."""
        data = await _adapted(bundle.analytics.get_health())
        return {**data, "database": _database_label(bundle), "backend": str(bundle.backend)}

    # --- Аккаунт и сессии --------------------------------------------------

    @router.post("/api/auth/register")
    async def register(body: RegisterBody, response: Response, bundle: Bundle) -> dict[str, Any]:
        """Создать аккаунт (ID + email + пароль) и сразу открыть сессию."""
        try:
            email = portal.normalize_email(body.email)
            await _adapted(bundle.portal.register_account(body.telegram_id, email, body.password))
            orgs = await _adapted(bundle.portal.list_orgs(body.telegram_id))
            token = await _adapted(
                bundle.portal.create_session(
                    body.telegram_id,
                    active_org_id=orgs[-1]["id"] if orgs else None,
                )
            )
        except portal.PortalError as exc:
            status = 409 if exc.code in {"account_exists", "email_exists"} else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        set_session_cookie(response, token, secure=cookie_secure, max_age=portal.SESSION_TTL)
        return {"authenticated": True, "telegram_id": body.telegram_id, "email": email}

    @router.post("/api/auth/login")
    async def login(
        body: LoginBody, request: Request, response: Response, bundle: Bundle
    ) -> dict[str, Any]:
        """Войти по Telegram ID или email: старую сессию гасим, новую — в cookie."""
        try:
            identifier = portal.login_identifier(body.login, body.telegram_id, body.email)
            telegram_id = await _adapted(bundle.portal.authenticate(identifier, body.password))
        except portal.PortalError as exc:
            status = 400 if exc.code == "bad_login" else 401
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        old = _token(request)
        if old:
            await _adapted(bundle.portal.destroy_session(old))
        orgs = await _adapted(bundle.portal.list_orgs(telegram_id))
        token = await _adapted(
            bundle.portal.create_session(
                telegram_id, active_org_id=orgs[-1]["id"] if orgs else None
            )
        )
        fresh = await _adapted(bundle.portal.resolve_session(token))
        if fresh is None:  # pragma: no cover - сессию только что создали
            raise HTTPException(status_code=401, detail="нужен вход на сайт")
        payload = await _me_payload(bundle, fresh)
        set_session_cookie(response, token, secure=cookie_secure, max_age=portal.SESSION_TTL)
        return payload

    @router.post("/api/auth/logout")
    async def logout(request: Request, response: Response, bundle: Bundle):
        """Погасить сессию и удалить cookie (идемпотентно)."""
        token = _token(request)
        if token:
            await _adapted(bundle.portal.destroy_session(token))
        clear_session_cookie(response)
        return {"authenticated": False}

    @router.get("/api/auth/me")
    async def me(request: Request, response: Response, bundle: Bundle) -> dict[str, Any]:
        """Кто я: организации, активная, роль и права (гость — ``authenticated=False``)."""
        response.headers["Cache-Control"] = "no-store"
        session = await _session(bundle, request)
        if session is None:
            return {"authenticated": False, "telegram_id": None, "email": None, "orgs": []}
        profile = await _me_payload(bundle, session)
        if (
            getattr(request.app.state, QUEUE_STATE, None) is not None
            and profile["active_org_id"] is not None
            and portal.PERM_MODERATE in profile["permissions"]
        ):
            profile["capabilities"] = {"delete_message": True}
            if not request.cookies.get(CSRF_COOKIE) and not request.app.state.csrf_required:
                token, _ = csrf_issue()
                response.set_cookie(
                    CSRF_COOKIE,
                    token,
                    secure=request.app.state.secure_cookies,
                    samesite="lax",
                    max_age=43200,
                )
        return profile

    @router.post("/api/auth/redeem")
    async def redeem(body: RedeemBody, request: Request, bundle: Bundle) -> dict[str, Any]:
        """Погасить код подключения или приглашения и войти в организацию."""
        session = await _require_session(bundle, request)
        try:
            result = await _adapted(bundle.portal.redeem_code(body.code, session["telegram_id"]))
        except portal.PortalError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await _adapted(
            bundle.portal.select_org(
                session["token"], int(result["org"]["id"]), session["telegram_id"]
            )
        )
        fresh = await _adapted(bundle.portal.resolve_session(session["token"]))
        if fresh is None:  # pragma: no cover - сессия есть, вход только что прошёл
            raise HTTPException(status_code=401, detail="нужен вход на сайт")
        return {**await _me_payload(bundle, fresh), "redeemed": result}

    # --- Организации, роли, участники --------------------------------------

    @router.get("/api/orgs")
    async def orgs(request: Request, bundle: Bundle) -> dict[str, Any]:
        """Организации, где состоит текущий аккаунт."""
        session = await _require_session(bundle, request)
        items = await _adapted(bundle.portal.list_orgs(session["telegram_id"]))
        return {"total": len(items), "items": items}

    @router.post("/api/orgs")
    async def create_org(body: OrgBody, request: Request, bundle: Bundle) -> dict[str, Any]:
        """Создать организацию (лимит на владельца -> 409) и сделать её активной."""
        session = await _require_session(bundle, request)
        try:
            org = await _adapted(bundle.portal.create_org(session["telegram_id"], name=body.name))
        except portal.PortalError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await _adapted(
            bundle.portal.select_org(session["token"], int(org["id"]), session["telegram_id"])
        )
        return {**org, "active": True}

    @router.post("/api/orgs/{org_id}/select")
    async def select_org(org_id: int, request: Request, bundle: Bundle) -> dict[str, Any]:
        """Переключить активную организацию сессии (не член — 403)."""
        session = await _require_session(bundle, request)
        try:
            await _adapted(
                bundle.portal.select_org(session["token"], org_id, session["telegram_id"])
            )
        except portal.PortalError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        fresh = await _adapted(bundle.portal.resolve_session(session["token"]))
        if fresh is None:  # pragma: no cover - сессия проверена выше
            raise HTTPException(status_code=401, detail="нужен вход на сайт")
        return await _me_payload(bundle, fresh)

    @router.get("/api/orgs/{org_id}/members")
    async def members(org_id: int, request: Request, bundle: Bundle) -> dict[str, Any]:
        """Участники организации: нужно право ``members`` (иначе 403)."""
        session = await _require_member(bundle, request, org_id)
        try:
            await _adapted(
                bundle.portal.ensure_permission(org_id, session["telegram_id"], portal.PERM_MEMBERS)
            )
        except portal.PortalError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        items = await _adapted(bundle.portal.members(org_id))
        return {"total": len(items), "items": items}

    @router.get("/api/orgs/{org_id}/roles")
    async def roles(org_id: int, request: Request, bundle: Bundle) -> dict[str, Any]:
        """Роли организации: готовые пресеты + свои, справочник прав и пресетов."""
        await _require_member(bundle, request, org_id)
        items = await _adapted(bundle.portal.list_roles(org_id))
        presets = [{"key": key, "name": portal.PRESETS[key]["name"]} for key in portal.PRESET_ORDER]
        return {
            "total": len(items),
            "items": items,
            "permissions": list(portal.ALL_PERMS),
            "presets": presets,
        }

    @router.post("/api/orgs/{org_id}/roles")
    async def create_role(
        org_id: int, body: RoleBody, request: Request, bundle: Bundle
    ) -> dict[str, Any]:
        """Своя роль: нет права — 403, занятый/кривой ключ — 400."""
        session = await _require_member(bundle, request, org_id)
        try:
            role = await _adapted(
                bundle.portal.create_role(
                    org_id, session["telegram_id"], body.key, body.name, body.perms
                )
            )
        except portal.PortalError as exc:
            status = 403 if exc.code == "forbidden" else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return role

    @router.post("/api/orgs/{org_id}/invite-codes")
    async def invite_code(
        org_id: int, body: InviteBody, request: Request, bundle: Bundle
    ) -> dict[str, Any]:
        """Код входа в эту организацию с выбранной ролью (для человека с аккаунтом)."""
        session = await _require_member(bundle, request, org_id)
        try:
            code = await _adapted(
                bundle.portal.create_invite_code(org_id, session["telegram_id"], body.role_key)
            )
        except portal.PortalError as exc:
            status = 403 if exc.code == "forbidden" else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        return code

    @router.get("/api/orgs/{org_id}/chats")
    async def org_chats(
        org_id: int,
        request: Request,
        bundle: Bundle,
        limit: int = Query(default=100, ge=1, le=500),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Чаты конкретной организации (членство обязательно, право не нужно)."""
        await _require_member(bundle, request, org_id)
        payload = await _adapted(
            bundle.analytics.list_chats(org_id=org_id, limit=limit, cursor=cursor)
        )
        return _page(payload)

    # --- Чтение для дашборда (org-скоупинг по сессии) ----------------------

    @router.get("/api/chats")
    async def chats(
        request: Request,
        bundle: Bundle,
        limit: int = Query(default=100, ge=1, le=500),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Чаты со сводными счётчиками (гость — все, сессия — только своя организация)."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["chats"])
        payload = await _adapted(
            bundle.analytics.list_chats(org_id=org_id, limit=limit, cursor=cursor)
        )
        return _page(payload)

    @router.get("/api/chats/{chat_id}")
    async def chat_detail(chat_id: int, request: Request, bundle: Bundle) -> dict[str, Any]:
        """Один чат с фильтрами и правилами приватности; вне организации — 404."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["chats"])
        chat = await _adapted(bundle.analytics.get_chat(chat_id, org_id=org_id))
        if chat is None:
            raise HTTPException(status_code=404, detail="чат не найден")
        return chat

    @router.get("/api/events")
    async def events(
        request: Request,
        bundle: Bundle,
        chat_id: int | None = None,
        verdict: str | None = Query(default=None, pattern="^(allow|review|block)$"),
        rule_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Журнал инцидентов: фильтры как в эталоне, пагинация — курсором или ``offset``."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["events"])
        payload = await _adapted(
            bundle.analytics.list_events(
                chat_id=chat_id,
                verdict=verdict,
                rule_id=rule_id,
                limit=limit,
                cursor=cursor or _offset_cursor(offset),
                org_id=org_id,
            )
        )
        return events_view(_page(payload))

    @router.get("/api/quarantine")
    async def quarantine(
        request: Request,
        bundle: Bundle,
        limit: int = Query(default=100, ge=1, le=500),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Очередь ручной проверки: открытые ``review``-события (``open`` = размер)."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["quarantine"])
        payload = await _adapted(
            bundle.analytics.list_quarantine(limit=limit, cursor=cursor, org_id=org_id)
        )
        return events_view(_page(payload, count_key="open"))

    @router.get("/api/dashboard")
    async def dashboard(
        request: Request,
        bundle: Bundle,
        days: int = Query(default=14, ge=1, le=90),
    ) -> dict[str, Any]:
        """KPI, поток по дням, вердикты и категории за окно ``days``."""
        org_id, scoped = await _read_scope(bundle, request, READ_PERMISSIONS["dashboard"])
        data = await _adapted(bundle.analytics.dashboard_stats(days=days, org_id=org_id))
        data["scoped"] = scoped
        return data

    @router.get("/api/rules")
    async def rules(
        request: Request,
        bundle: Bundle,
        chat_id: int | None = None,
    ) -> dict[str, Any]:
        """Фильтры чата и топ сработавших правил (с метаданными каталога)."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["rules"])
        data = await _adapted(bundle.analytics.list_rules(chat_id=chat_id, org_id=org_id))
        return rules_view(data)

    @router.get("/api/graph")
    async def graph(
        request: Request,
        bundle: Bundle,
        chat_id: int | None = None,
        limit: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        """Граф связей «правило -> категория» по последним событиям."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["graph"])
        data = await _adapted(
            bundle.analytics.link_graph(chat_id=chat_id, limit=limit, org_id=org_id)
        )
        return graph_view(data)

    @router.get("/api/users")
    async def users(
        request: Request,
        bundle: Bundle,
        chat_id: int | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Участники чата с активными предупреждениями и наказаниями."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["users"])
        payload = await _adapted(
            bundle.analytics.list_users(chat_id=chat_id, limit=limit, cursor=cursor, org_id=org_id)
        )
        return _page(payload)

    @router.get("/api/punishments")
    async def punishments(
        request: Request,
        bundle: Bundle,
        chat_id: int | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Реестр наказаний (авто и ручных), сначала новые."""
        org_id, _scoped = await _read_scope(bundle, request, READ_PERMISSIONS["punishments"])
        payload = await _adapted(
            bundle.analytics.list_punishments(
                chat_id=chat_id, limit=limit, cursor=cursor, org_id=org_id
            )
        )
        return _page(payload)

    return router


__all__ = ["READ_PERMISSIONS", "SESSION_COOKIE", "UNAVAILABLE_DETAIL", "bundle_router"]
