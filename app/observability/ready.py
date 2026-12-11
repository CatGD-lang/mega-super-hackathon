"""Проверка готовности (``/api/ready``): БД, кэш и произвольные чек-листы.

``build_ready`` никогда не бросает: каждый чек ограничен таймаутом 1 с и
превращает любое исключение в ``ok=False``. Статус ``degraded`` даёт HTTP 503.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

CHECK_TIMEOUT = 1.0


async def _run_check(name: str, factory: Callable[[], Awaitable[bool]]) -> dict[str, Any]:
    """Выполнить один чек с таймаутом; вернуть ``{ok, duration_ms, error?}``."""
    started = time.perf_counter()
    try:
        ok = await asyncio.wait_for(factory(), timeout=CHECK_TIMEOUT)
    except TimeoutError:
        return {
            "ok": False,
            "error": "timeout",
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    except Exception as exc:  # noqa: BLE001 - чек не должен ронять готовность
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
        }
    return {
        "ok": bool(ok),
        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
    }


def _cache_check_factory(cache: Any) -> Callable[[], Awaitable[bool]] | None:
    """Обернуть ``cache.ping()`` в фабрику, если он есть."""
    ping = getattr(cache, "ping", None)
    if ping is None:
        return None
    return ping


async def build_ready(
    bundle: Any,
    *,
    cache: Any = None,
    extra_checks: dict[str, Awaitable[bool]] | None = None,
) -> tuple[dict[str, Any], int]:
    """Собрать отчёт готовности ``(payload, http_status)``. Никогда не бросает."""
    checks: dict[str, Any] = {}

    ping = getattr(bundle, "ping", None)
    if ping is not None:
        checks["database"] = await _run_check("database", ping)
    else:
        checks["database"] = {"ok": False, "error": "bundle.ping отсутствует"}

    cache_factory = _cache_check_factory(cache)
    if cache is not None:
        if cache_factory is not None:
            checks["cache"] = await _run_check("cache", cache_factory)
        else:
            checks["cache"] = {"ok": True, "error": None}

    for name, awaitable in (extra_checks or {}).items():
        checks[name] = await _run_check(name, lambda awaitable=awaitable: awaitable)

    status = "ok" if all(check.get("ok") for check in checks.values()) else "degraded"
    payload = {
        "status": status,
        "backend": getattr(bundle, "backend", "unknown"),
        "checks": checks,
    }
    return payload, 200 if status == "ok" else 503


async def _resolve_bundle(bundle_getter: Callable[[], Any]) -> Any:
    """Получить bundle из getter (sync или async)."""
    bundle = bundle_getter()
    if inspect.isawaitable(bundle):
        bundle = await bundle
    return bundle


def ready_router(bundle_getter: Callable[[], Any]) -> APIRouter:
    """Роутер с ``GET /api/ready`` поверх ``build_ready``."""
    router = APIRouter()

    @router.get("/api/ready", include_in_schema=False)
    async def ready() -> JSONResponse:
        try:
            bundle = await _resolve_bundle(bundle_getter)
            payload, status = await build_ready(bundle)
        except Exception as exc:  # noqa: BLE001 - эндпоинт всегда отвечает JSON
            payload = {
                "status": "degraded",
                "backend": "unknown",
                "checks": {"internal": {"ok": False, "error": str(exc)}},
            }
            status = 503
        return JSONResponse(payload, status_code=status)

    return router


__all__ = [
    "CHECK_TIMEOUT",
    "build_ready",
    "ready_router",
]
