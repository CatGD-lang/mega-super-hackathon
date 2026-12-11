"""Веб-дашборд «Щит-Контур»: статика сайта + API над ``data/bot.db``.

Запуск из корня репозитория (не из каталога web/, иначе пакет ``app``
ядра бота не найдётся):

    .venv/Scripts/python.exe -m uvicorn web.app:app --port 8090

Маршруты ``/api/*`` монтируются раньше статики и потому имеют приоритет.
Сайт в ``web/site/`` отдаётся как есть: визуал не меняется, меняется только
источник данных — вместо синтетики JS может читать эти эндпоинты.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles

from web import db_api

WEB_DIR = Path(__file__).resolve().parent
SITE_DIR = WEB_DIR / "site"


def create_app(db_path: Path | str | None = None) -> FastAPI:
    """Фабрика приложения; без аргумента берёт ``data/bot.db`` проекта."""
    resolved = Path(db_path) if db_path is not None else db_api.default_db_path()
    resolved = resolved.resolve()
    app = FastAPI(
        title="Щит-Контур API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    async def _fetch(call: Any) -> Any:
        """Открыть read-only соединение, выполнить запрос, закрыть."""
        if not resolved.exists():
            raise HTTPException(status_code=503, detail="база данных не найдена: data/bot.db")
        try:
            async with db_api.open_db(resolved) as conn:
                return await call(conn)
        except sqlite3.Error as exc:  # схема не мигрирована / битый файл
            raise HTTPException(status_code=503, detail=f"база данных недоступна: {exc}") from exc

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        data = await _fetch(db_api.get_health)
        return {**data, "database": str(resolved)}

    @app.get("/api/chats")
    async def chats() -> dict[str, Any]:
        items = await _fetch(db_api.list_chats)
        return {"total": len(items), "items": items}

    @app.get("/api/chats/{chat_id}")
    async def chat_detail(chat_id: int) -> dict[str, Any]:
        chat = await _fetch(lambda conn: db_api.get_chat(conn, chat_id))
        if chat is None:
            raise HTTPException(status_code=404, detail="чат не найден")
        return chat

    @app.get("/api/events")
    async def events(
        chat_id: int | None = None,
        verdict: str | None = Query(default=None, pattern="^(allow|review|block)$"),
        rule_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return await _fetch(
            lambda conn: db_api.list_events(
                conn,
                chat_id=chat_id,
                verdict=verdict,
                rule_id=rule_id,
                limit=limit,
                offset=offset,
            )
        )

    @app.get("/api/quarantine")
    async def quarantine(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return await _fetch(lambda conn: db_api.list_quarantine(conn, limit=limit))

    @app.get("/api/dashboard")
    async def dashboard(days: int = Query(default=14, ge=1, le=90)) -> dict[str, Any]:
        return await _fetch(lambda conn: db_api.dashboard_stats(conn, days=days))

    @app.get("/api/rules")
    async def rules(chat_id: int | None = None) -> dict[str, Any]:
        return await _fetch(lambda conn: db_api.list_rules(conn, chat_id=chat_id))

    @app.get("/api/graph")
    async def graph(
        chat_id: int | None = None,
        limit: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        return await _fetch(lambda conn: db_api.link_graph(conn, chat_id=chat_id, limit=limit))

    @app.get("/api/users")
    async def users(
        chat_id: int | None = None,
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, Any]:
        return await _fetch(lambda conn: db_api.list_users(conn, chat_id=chat_id, limit=limit))

    @app.get("/api/punishments")
    async def punishments(
        chat_id: int | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        return await _fetch(
            lambda conn: db_api.list_punishments(conn, chat_id=chat_id, limit=limit)
        )

    # Статику монтируем последней: маршруты /api/* имеют приоритет.
    app.mount("/", StaticFiles(directory=SITE_DIR, html=True), name="site")
    return app


app = create_app()
