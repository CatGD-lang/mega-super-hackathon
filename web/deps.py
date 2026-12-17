"""Зависимости FastAPI для веб-API Phylax Chat Manager.

Тонкий слой над ``request.app.state`` и ``request.state``, чтобы роутеры
(аналитика A4, фронт A14) не лезли в глобальные объекты напрямую.

Всё подключается через ``app = create_app(...)`` и ``app.state.bundle =
StoreBundle`` (store + portal + analytics). Если бандла нет — 503.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request
from starlette.datastructures import State

__all__ = [
    "get_analytics",
    "get_bundle",
    "get_org_id",
    "get_portal",
    "get_state",
    "get_store",
    "require_org",
]


def get_state(request: Request) -> State:
    """Состояние приложения (``request.app.state``)."""
    return request.app.state


def get_bundle(request: Request) -> Any:
    """``StoreBundle`` из ``app.state.bundle`` или 503, если не подключён."""
    bundle = getattr(request.app.state, "bundle", None)
    if bundle is None:
        raise HTTPException(status_code=503, detail="хранилище данных не подключено")
    return bundle


def get_store(request: Request) -> Any:
    """``Store`` (данные бота) из бандла."""
    return get_bundle(request).store


def get_portal(request: Request) -> Any:
    """``PortalStore`` (аккаунты/организации/сессии) из бандла."""
    return get_bundle(request).portal


def get_analytics(request: Request) -> Any:
    """``AnalyticsStore`` (read-модели дашборда) из бандла."""
    return get_bundle(request).analytics


def get_org_id(request: Request) -> int | None:
    """Активная организация из ``request.state.org_id`` (или ``None``)."""
    value = getattr(request.state, "org_id", None)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def require_org(org_id: int | None = Depends(get_org_id)) -> int:
    """Требовать организацию: ``None`` -> 401, неположительный id -> 403.

    Работает и как обычная функция (``require_org(7)``), и как зависимость
    (``Depends(require_org)`` — тогда ``org_id`` берётся из состояния сессии).
    """
    if org_id is None:
        raise HTTPException(status_code=401, detail="требуется вход в организацию")
    if org_id <= 0:
        raise HTTPException(status_code=403, detail="нет доступа к организации")
    return org_id
