"""Контракт узкого порта очереди: SQLite-эталон и паритет PostgreSQL.

Проверяем смысл legacy-фильтров (``review`` без ``manual:*``), chat-scope карточки
и экспорта, а также то, что текст инцидента не отдаётся чужому чату по одному
``event_id``. PG-часть скипается без ``SHIELD_PG_DSN``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import aiosqlite
import pytest

from app.db.repositories import (
    EventRepository,
    PunishmentRepository,
    Repositories,
    SeenUsersRepository,
    WarningRepository,
)
from app.services.queue import (
    DAY,
    EXPORT_ROW_LIMIT,
    IncidentTextStore,
    QueueService,
    QueueStore,
    SqliteQueueStore,
)
from tests import pg_support

CHAT_ID = -1001
OTHER_CHAT = -1002
USER = 5
NOW = 2_000_000_000


async def _sqlite_store(
    conn: aiosqlite.Connection, *, clock: Callable[[], float] = lambda: NOW
) -> SqliteQueueStore:
    return SqliteQueueStore(Repositories.from_connection(conn), clock=clock)


async def _add_event(
    conn: aiosqlite.Connection,
    *,
    chat_id: int = CHAT_ID,
    verdict: str = "review",
    action: str = "notify_admins",
    score: int = 0,
    created_at: int = NOW,
) -> int:
    return await EventRepository(conn).add(
        chat_id,
        verdict=verdict,
        message_id=10,
        user_id=USER,
        score=score,
        findings=[{"rule_id": "spam.ads", "category": "SPAM", "score": score}],
        action=action,
        rule_id="spam.ads",
        now=created_at,
    )


async def _seed_sqlite(conn: aiosqlite.Connection) -> dict[int, int]:
    """Те же данные, что у PG: 12 review (первый уже разобран), block и чужой чат."""
    ids: dict[int, int] = {}
    for score in range(12):
        ids[score] = await _add_event(conn, score=score, created_at=NOW + score)
    # Первый случай уже решён вручную — в очередь не попадает.
    await EventRepository(conn).mark_action(ids[0], "manual:keep")
    ids[30] = await _add_event(
        conn, score=30, verdict="block", action="delete+warn", created_at=NOW + 13
    )
    ids[40] = await _add_event(conn, chat_id=OTHER_CHAT, score=40, created_at=NOW + 14)
    ids[50] = await _add_event(conn, score=50, verdict="block", created_at=NOW - 8 * DAY)

    await SeenUsersRepository(conn).touch(CHAT_ID, USER, username="ivan", full_name="Иван", now=NOW)
    await PunishmentRepository(conn).add(
        CHAT_ID, USER, "mute", source="auto", reason="спам", now=NOW
    )
    await WarningRepository(conn).add(CHAT_ID, USER, reason="флуд", now=NOW)
    texts = IncidentTextStore(conn, clock=lambda: NOW)
    await texts.save(ids[0], CHAT_ID, "секрет", now=NOW)
    await texts.save(ids[40], OTHER_CHAT, "чужой", now=NOW)
    return ids


async def _assert_contract(store: QueueStore, ids: dict[int, int]) -> None:
    """Одинаковые ожидания для обоих бэкендов."""
    assert await store.count_open_cases(CHAT_ID) == 11
    page = await store.open_cases(CHAT_ID, limit=10, offset=0)
    assert [event.score for event in page] == list(range(11, 1, -1))
    tail = await store.open_cases(CHAT_ID, limit=10, offset=10)
    assert [event.score for event in tail] == [1]

    # Карточка своего чата и полный отказ на чужой event_id.
    assert await store.get_event(OTHER_CHAT, ids[0]) is None
    assert await store.get_event(CHAT_ID, ids[40]) is None
    service = QueueService(store=store, clock=lambda: NOW)
    card = await service.case(CHAT_ID, ids[0])
    assert card is not None
    assert card.text == "секрет"
    assert card.author is not None and card.author.username == "ivan"
    assert [warning.reason for warning in card.warnings] == ["флуд"]
    assert [item.kind for item in card.punishments] == ["mute"]

    # Чужой текст не отдаётся ни по чужому событию, ни чужому чату.
    assert await store.get_incident_text(OTHER_CHAT, ids[0]) is None
    assert await store.get_incident_text(CHAT_ID, ids[40]) is None
    assert await store.get_incident_text(OTHER_CHAT, ids[40]) == "чужой"

    # Экспорт: только свой чат, старые сверху, окно периода.
    result = await service.export(CHAT_ID, period=DAY)
    assert [row[5] for row in result.rows] == [str(score) for score in range(12)] + ["30"]
    assert result.truncated is False

    page_result = await service.open_cases(CHAT_ID, page=5)
    assert (page_result.total, page_result.page, page_result.pages) == (11, 2, 2)


async def test_sqlite_reference_is_structural_port(db: aiosqlite.Connection) -> None:
    store = await _sqlite_store(db)
    assert isinstance(store, QueueStore)

    repos = Repositories.from_connection(db)
    service = QueueService(repos, clock=lambda: NOW)
    assert isinstance(service.store, SqliteQueueStore)
    # Прямая инъекция без SQLite-фасада (как будет у PG-рантайма).
    assert QueueService(store=store, clock=lambda: NOW).store is store


async def test_sqlite_contract(db: aiosqlite.Connection) -> None:
    ids = await _seed_sqlite(db)
    await _assert_contract(await _sqlite_store(db), ids)


async def test_sqlite_text_requires_same_chat_row(db: aiosqlite.Connection) -> None:
    own = await _add_event(db)
    foreign = await _add_event(db, chat_id=OTHER_CHAT)
    texts = IncidentTextStore(db, clock=lambda: NOW)
    await texts.save(own, CHAT_ID, "свой", now=NOW)
    # Строка текста помечена нашим чатом, но событие — чужое: не отдаём.
    await texts.save(foreign, CHAT_ID, "подмена", now=NOW)

    store = await _sqlite_store(db)
    assert await store.get_incident_text(CHAT_ID, own) == "свой"
    assert await store.get_incident_text(CHAT_ID, foreign) is None


async def test_export_truncates(db: aiosqlite.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr("app.services.queue.EXPORT_ROW_LIMIT", 2)
    for index in range(3):
        await _add_event(db, score=index, created_at=NOW - index)
    service = QueueService(store=await _sqlite_store(db), clock=lambda: NOW)
    result = await service.export(CHAT_ID, period=DAY)
    assert result.truncated is True
    assert len(result.rows) == 2
    assert EXPORT_ROW_LIMIT > 2  # исходная константа не испорчена


# --- PostgreSQL ----------------------------------------------------------------


async def _seed_pg(conn: Any) -> dict[int, int]:
    ids: dict[int, int] = {}
    for score in range(12):
        ids[score] = await conn.fetchval(
            """
            INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                               findings, action, rule_id, created_at)
            VALUES ($1, 10, $2, 'review', $3, $4::jsonb, 'notify_admins',
                    'spam.ads', $5)
            RETURNING id
            """,
            CHAT_ID,
            USER,
            score,
            f'[{{"rule_id": "spam.ads", "category": "SPAM", "score": {score}}}]',
            NOW + score,
        )
    # Первый случай уже решён вручную — в очередь не попадает.
    await conn.execute("UPDATE events SET action = 'manual:keep' WHERE id = $1", ids[0])
    ids[30] = await conn.fetchval(
        """
        INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                           findings, action, rule_id, created_at)
        VALUES ($1, 10, $2, 'block', 30, '[{"category": "SPAM"}]'::jsonb,
                'delete+warn', 'spam.ads', $3)
        RETURNING id
        """,
        CHAT_ID,
        USER,
        NOW + 13,
    )
    ids[40] = await conn.fetchval(
        """
        INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                           findings, action, rule_id, created_at)
        VALUES ($1, 10, $2, 'review', 40, '[{"category": "SPAM"}]'::jsonb,
                'notify_admins', 'spam.ads', $3)
        RETURNING id
        """,
        OTHER_CHAT,
        USER,
        NOW + 14,
    )
    ids[50] = await conn.fetchval(
        """
        INSERT INTO events(chat_id, message_id, user_id, verdict, score,
                           findings, action, rule_id, created_at)
        VALUES ($1, 10, $2, 'block', 50, '[{"category": "SPAM"}]'::jsonb,
                'notify_admins', 'spam.ads', $3)
        RETURNING id
        """,
        CHAT_ID,
        USER,
        NOW - 8 * DAY,
    )

    await conn.execute(
        """
        INSERT INTO seen_users(chat_id, user_id, username, full_name,
                               first_seen, last_seen, joined_at)
        VALUES ($1, $2, 'ivan', 'Иван', $3, $3, NULL)
        """,
        CHAT_ID,
        USER,
        NOW,
    )
    await conn.execute(
        """
        INSERT INTO punishments(chat_id, user_id, kind, until, source,
                                moderator_id, reason, event_id, created_at)
        VALUES ($1, $2, 'mute', NULL, 'auto', NULL, 'спам', NULL, $3)
        """,
        CHAT_ID,
        USER,
        NOW,
    )
    await conn.execute(
        """
        INSERT INTO warnings(chat_id, user_id, moderator_id, rule_id, reason,
                             created_at, expires_at, revoked_at)
        VALUES ($1, $2, NULL, NULL, 'флуд', $3, NULL, NULL)
        """,
        CHAT_ID,
        USER,
        NOW,
    )
    await conn.execute(
        """
        INSERT INTO incident_texts(event_id, chat_id, text, created_at)
        VALUES ($1, $2, 'секрет', $3), ($4, $5, 'чужой', $3)
        """,
        ids[0],
        CHAT_ID,
        NOW,
        ids[40],
        OTHER_CHAT,
    )
    return ids


@pytest.mark.skipif(not pg_support.available(), reason="SHIELD_PG_DSN is not set")
async def test_pg_parity_with_sqlite(db: aiosqlite.Connection) -> None:
    if pg_support.driver_kind() != "asyncpg":
        pytest.skip("asyncpg is required for PgBotQueueStore parity")

    from uuid import uuid4

    import asyncpg

    from app.db.pg.bot_queue import PgBotQueueStore
    from app.db.pg.migrate import apply_schema

    sqlite_ids = await _seed_sqlite(db)
    conn = await asyncpg.connect(pg_support.PG_DSN, command_timeout=20)
    schema = f"sync_bot_queue_{uuid4().hex}"
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        try:
            await conn.execute(f"SET search_path TO {schema}")
            await apply_schema(conn)
            pg_ids = await _seed_pg(conn)
            await _assert_contract(await _sqlite_store(db), sqlite_ids)
            store = PgBotQueueStore(conn)
            await _assert_contract(store, pg_ids)
            await conn.execute(
                "INSERT INTO events (id, chat_id, verdict, created_at) "
                "VALUES ($1, $2, 'allow', $3)",
                pg_ids[0],
                CHAT_ID,
                NOW + DAY,
            )
            assert await QueueService(store=store).case(CHAT_ID, pg_ids[0]) is None
        finally:
            await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await conn.close()
