"""Проверки провенанса событий: доверенный ``bot_id`` и точная цель удаления.

Без ``SHIELD_PG_DSN`` PG-кейс скипается: обычный прогон не требует живого
Postgres. PG-кейс работает в одноразовой схеме (baseline + все миграции), чтобы
не трогать ``public`` и не зависеть от порядка чужих тестов.

Проверяется главное:

* ``bot_id`` берётся только у доверенного ``Bot`` (см. тесты хендлера), а
  запись в PG кладёт его в ``events.bot_id``;
* SQLite-фасет (без колонки) продолжает принимать события — ``bot_id``
  отбрасывается хелпером, а не роняет запись;
* чтение цели удаления требует **все** три части ключа
  ``(created_at, id, org_id)`` и не отдаёт строку без ``bot_id``/``message_id``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from app.db.event_provenance import (
    DeleteTarget,
    positive_bot_id,
    read_delete_target,
    record_event,
    trusted_bot_id,
)
from app.db.pg.migrate import MIGRATIONS_DIR, apply_schema
from app.db.pg.moderation import PgStore
from app.db.schema.versions import apply_registry, load_migrations
from tests.pg_support import PG_DSN
from tests.pg_support import available as pg_available

CHAT = -1001
ORG = 55
OTHER_ORG = 56
BOT = 777
NOW = 1_800_000_000
COMMAND_TIMEOUT = 300.0

requires_pg = pytest.mark.skipif(not pg_available(), reason="SHIELD_PG_DSN не задан")


# ------------------------------------------------------ чистые хелперы ------


class BotAwareEvents:
    """Фейк PG-фасета: ``add`` принимает ``bot_id``."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def add(
        self,
        chat_id: int,
        *,
        verdict: str,
        bot_id: int | None = None,
        **fields: Any,
    ) -> int:
        self.calls.append({"chat_id": chat_id, "verdict": verdict, "bot_id": bot_id, **fields})
        return 1


class PlainEvents:
    """Фейк SQLite-фасета: ``add`` про ``bot_id`` не знает."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def add(self, chat_id: int, *, verdict: str, **fields: Any) -> int:
        self.calls.append({"chat_id": chat_id, "verdict": verdict, **fields})
        return 1


class TargetEvents:
    """Фейк только с точным чтением цели удаления."""

    def __init__(self, target: DeleteTarget | None) -> None:
        self.target = target
        self.calls: list[dict[str, int]] = []

    async def delete_target(self, *, created_at: int, event_id: int, org_id: int) -> Any:
        self.calls.append({"created_at": created_at, "event_id": event_id, "org_id": org_id})
        return self.target


class BrokenBot:
    """``id`` недоступен: доверенный бот не должен ронять хендлер."""

    @property
    def id(self) -> int:
        raise RuntimeError("нет связи")


def test_positive_bot_id_rejects_bool_zero_and_non_int() -> None:
    assert positive_bot_id(1) == 1
    assert positive_bot_id(BOT) == BOT
    for bad in (None, True, False, 0, -1, "1", 1.0):
        assert positive_bot_id(bad) is None


def test_trusted_bot_id_uses_object_attribute_only() -> None:
    assert trusted_bot_id(SimpleNamespace(id=BOT)) == BOT
    assert trusted_bot_id(None) is None
    assert trusted_bot_id(SimpleNamespace(id=0)) is None
    assert trusted_bot_id(SimpleNamespace(id=True)) is None
    assert trusted_bot_id(BrokenBot()) is None


async def test_record_event_forwards_bot_id_to_pg_facet() -> None:
    events = BotAwareEvents()

    event_id = await record_event(events, CHAT, bot_id=BOT, verdict="block", message_id=10)

    assert event_id == 1
    assert events.calls == [{"chat_id": CHAT, "verdict": "block", "bot_id": BOT, "message_id": 10}]


async def test_record_event_drops_bot_id_for_sqlite_facet() -> None:
    events = PlainEvents()

    await record_event(events, CHAT, bot_id=BOT, verdict="allow", now=NOW)

    assert events.calls == [{"chat_id": CHAT, "verdict": "allow", "now": NOW}]


async def test_record_event_ignores_invalid_bot_id() -> None:
    events = BotAwareEvents()

    await record_event(events, CHAT, bot_id=0, verdict="allow")

    assert events.calls[0]["bot_id"] is None


async def test_read_delete_target_is_none_for_backend_without_provenance() -> None:
    assert await read_delete_target(PlainEvents(), created_at=NOW, event_id=1, org_id=ORG) is None


async def test_read_delete_target_passes_exact_scoped_key() -> None:
    target = DeleteTarget(
        event_id=9,
        created_at=NOW,
        org_id=ORG,
        chat_id=CHAT,
        message_id=10,
        bot_id=BOT,
    )
    events = TargetEvents(target)

    found = await read_delete_target(events, created_at=NOW, event_id=9, org_id=ORG)

    assert found == target
    assert events.calls == [{"created_at": NOW, "event_id": 9, "org_id": ORG}]


async def test_sqlite_event_record_still_works_with_bot_id(store: Any) -> None:
    """SQLite-бэкенд не знает ``bot_id``, но событие пишется как раньше."""
    event_id = await record_event(
        store.events, CHAT, bot_id=BOT, verdict="allow", message_id=3, now=NOW
    )

    event = await store.events.get(event_id)
    assert event is not None
    assert event.verdict == "allow"


# ------------------------------------------------------- PostgreSQL ---------


@pytest_asyncio.fixture
async def pg_store() -> AsyncIterator[PgStore]:
    """Одноразовая схема: baseline + все миграции, без общего ``public``."""
    if not pg_available():
        pytest.skip("SHIELD_PG_DSN не задан")
    conn = await asyncpg.connect(PG_DSN, command_timeout=COMMAND_TIMEOUT)
    schema = f"shield_prov_probe_{uuid.uuid4().hex[:12]}"
    quoted = f'"{schema}"'
    try:
        await conn.execute(f"CREATE SCHEMA {quoted}")
        await conn.execute(f"SET search_path TO {quoted}")
        await apply_schema(conn)
        applied = await apply_registry(conn, load_migrations(MIGRATIONS_DIR))
        assert "001_event_bot_id" in applied.applied
        yield PgStore(conn)
    finally:
        try:
            await conn.execute("RESET search_path")
            await conn.execute(f"DROP SCHEMA IF EXISTS {quoted} CASCADE")
        finally:
            await conn.close()


async def _seed_chat(store: PgStore, *, org_id: int | None = ORG) -> None:
    await store.chats.get_or_create(CHAT, now=NOW)
    async with store.connection() as conn:
        await conn.execute(
            "UPDATE chats SET org_id = $1 WHERE chat_id = $2",
            org_id,
            CHAT,
        )


@requires_pg
async def test_pg_event_keeps_bot_id_and_exact_target_read(pg_store: PgStore) -> None:
    store = pg_store
    await _seed_chat(store)

    event_id = await store.events.add(
        CHAT,
        verdict="block",
        message_id=10,
        bot_id=BOT,
        now=NOW,
    )

    async with store.connection() as conn:
        stored = await conn.fetchval("SELECT bot_id FROM events WHERE id = $1", event_id)
    assert stored == BOT

    target = await read_delete_target(store.events, created_at=NOW, event_id=event_id, org_id=ORG)
    assert target == DeleteTarget(
        event_id=event_id,
        created_at=NOW,
        org_id=ORG,
        chat_id=CHAT,
        message_id=10,
        bot_id=BOT,
    )

    # Точный ключ: любая подмена части ключа цель не отдаёт.
    assert (
        await read_delete_target(store.events, created_at=NOW + 1, event_id=event_id, org_id=ORG)
        is None
    )
    assert (
        await read_delete_target(store.events, created_at=NOW, event_id=event_id, org_id=OTHER_ORG)
        is None
    )
    assert (
        await read_delete_target(store.events, created_at=NOW, event_id=event_id + 1, org_id=ORG)
        is None
    )

    # Событие без bot_id — не цель удаления: удалять «каким-нибудь» ботом нельзя.
    legacy_id = await store.events.add(CHAT, verdict="allow", message_id=11, now=NOW)
    assert (
        await read_delete_target(store.events, created_at=NOW, event_id=legacy_id, org_id=ORG)
        is None
    )


@requires_pg
async def test_pg_event_rejects_invalid_bot_id(pg_store: PgStore) -> None:
    store = pg_store
    await _seed_chat(store)

    for bad in (0, -5, True):
        with pytest.raises(ValueError):
            await store.events.add(CHAT, verdict="allow", bot_id=bad, now=NOW)


@requires_pg
async def test_pg_delete_target_requires_positive_scope(pg_store: PgStore) -> None:
    for kwargs in (
        {"created_at": NOW, "event_id": 0, "org_id": ORG},
        {"created_at": NOW, "event_id": 1, "org_id": 0},
        {"created_at": -1, "event_id": 1, "org_id": ORG},
    ):
        with pytest.raises(ValueError):
            await read_delete_target(pg_store.events, **kwargs)
