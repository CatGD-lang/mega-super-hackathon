"""ContextMiddleware: старый SQLite-путь без изменений и новый store-путь без ``data["db"]``.

Фиксируем контракт инъекции (см. докстринг ``app.middlewares.context``):

* ``ContextMiddleware(conn, settings, moderation)`` — как раньше: ``data["db"]`` есть,
  ``data["repos"]`` — ``Repositories`` на этом же соединении;
* ``ContextMiddleware(settings=..., store=..., moderation=...)`` — ``data["repos"] = store``,
  ``data["db"]`` отсутствует, SQLite не открывается;
* ровно один источник; ``store`` обязан иметь все фасеты, сырое соединение — ``TypeError``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.db.repositories import Repositories
from app.middlewares import context as context_module
from app.middlewares.context import STORE_FACETS, ContextMiddleware
from app.utils.settings import Settings


def make_settings() -> Settings:
    return Settings(bot_token="123456789:" + "A" * 35, allowed_chat_ids=())


class Handler:
    """Следующий в цепочке: запоминает ``data`` и возвращает маркер."""

    def __init__(self) -> None:
        self.calls = 0
        self.data: dict[str, Any] | None = None

    async def __call__(self, event: object, data: dict[str, Any]) -> str:
        self.calls += 1
        self.data = dict(data)
        return "handled"


class FakeStore:
    """``Store`` с необходимыми фасетами: не открывает и не имитирует SQL."""

    def __init__(self) -> None:
        for name in STORE_FACETS:
            setattr(self, name, SimpleNamespace(name=name))


# --- SQLite-путь: точное прежнее поведение ---------------------------------


async def test_sqlite_path_sets_db_and_repositories(db):
    settings = make_settings()
    handler = Handler()
    middleware = ContextMiddleware(db, settings)

    assert await middleware(handler, object(), {}) == "handled"
    assert handler.calls == 1
    data = handler.data
    assert data is not None
    assert data["db"] is db
    assert isinstance(data["repos"], Repositories)
    # Репозитории построены на том же соединении, что и раньше.
    assert data["repos"].chats.conn is db
    assert data["portal_store"].conn is db
    assert data["app_settings"] is settings
    assert data["moderation"] is None
    assert middleware.store_mode is False
    assert middleware.conn is db


async def test_sqlite_path_keeps_positional_moderation(db):
    sentinel = object()
    handler = Handler()
    middleware = ContextMiddleware(db, make_settings(), sentinel)

    assert await middleware(handler, object(), {}) == "handled"
    assert handler.data["moderation"] is sentinel


# --- Store-путь: явный контракт без SQLite ---------------------------------


async def test_store_path_injects_store_and_no_db():
    settings = make_settings()
    store = FakeStore()
    moderation = object()
    handler = Handler()
    middleware = ContextMiddleware(settings=settings, store=store, moderation=moderation)

    assert await middleware(handler, object(), {}) == "handled"
    data = handler.data
    assert data is not None
    assert data["repos"] is store
    assert data["moderation"] is moderation
    assert data["app_settings"] is settings
    assert "db" not in data
    assert "portal_store" not in data
    assert middleware.conn is None
    assert middleware.store_mode is True


async def test_store_path_never_builds_repositories(monkeypatch):
    """Store-путь не должен строить ``Repositories`` и открывать SQLite."""

    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("store-путь не должен трогать SQLite/Repositories")

    monkeypatch.setattr(context_module.Repositories, "from_connection", staticmethod(boom))
    store = FakeStore()
    handler = Handler()
    middleware = ContextMiddleware(settings=make_settings(), store=store)

    assert await middleware(handler, object(), {}) == "handled"
    assert handler.data["repos"] is store
    assert "db" not in handler.data


async def test_real_store_fixture_is_accepted(store):
    """Существующая фикстура ``store`` (SQLite-Store из контракта) подходит как есть."""
    handler = Handler()
    middleware = ContextMiddleware(settings=make_settings(), store=store)

    assert await middleware(handler, object(), {}) == "handled"
    assert handler.data["repos"] is store
    assert "db" not in handler.data


# --- Проверки сборки: нет тихого отката ------------------------------------


def test_exactly_one_source_required():
    settings = make_settings()
    with pytest.raises(ValueError):
        ContextMiddleware(settings=settings)
    with pytest.raises(ValueError):
        ContextMiddleware(object(), settings, store=FakeStore())


def test_settings_required():
    with pytest.raises(ValueError):
        ContextMiddleware(store=FakeStore())


def test_store_must_have_all_facets():
    partial = SimpleNamespace(chats=object(), events=object())
    with pytest.raises(TypeError) as excinfo:
        ContextMiddleware(settings=make_settings(), store=partial)
    assert "filters" in str(excinfo.value)


async def test_raw_connection_is_rejected_as_store(db):
    """Сырое ``aiosqlite.Connection`` не выдаёт себя за ``Store``."""
    with pytest.raises(TypeError):
        ContextMiddleware(settings=make_settings(), store=db)
