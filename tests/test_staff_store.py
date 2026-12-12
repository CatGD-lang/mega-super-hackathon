"""SQLite-хранилище сотрудников и паритет/атомарность PostgreSQL (``staff``)."""

from __future__ import annotations

import aiosqlite
import pytest

from app.commands import Access
from app.services.staff import (
    AUDITOR,
    MODERATOR,
    StaffRepository,
    StaffStore,
    staff_access,
)
from tests import pg_support

CHAT_ID = -1001
OTHER_CHAT = -1002
USER = 42
ADMIN = 7
NOW = 1_800_000_000


async def _fetch(
    conn: aiosqlite.Connection, chat_id: int, user_id: int
) -> tuple[int, int, str, int | None, int] | None:
    async with conn.execute(
        """
        SELECT chat_id, user_id, role, added_by, created_at FROM staff
        WHERE chat_id = ? AND user_id = ?
        """,
        (chat_id, user_id),
    ) as cur:
        row = await cur.fetchone()
    return None if row is None else tuple(row)  # type: ignore[return-value]


async def test_sqlite_set_role_added_changed_same(db: aiosqlite.Connection) -> None:
    store = StaffRepository(db)
    assert await store.get_role(CHAT_ID, USER) is None

    assert await store.set_role(CHAT_ID, USER, MODERATOR, added_by=ADMIN, now=NOW) == "added"
    assert await store.get_role(CHAT_ID, USER) == MODERATOR

    # Та же роль — "same": added_by не перезаписывается (как в эталоне).
    assert await store.set_role(CHAT_ID, USER, MODERATOR, added_by=999, now=NOW + 5) == "same"
    assert await _fetch(db, CHAT_ID, USER) == (CHAT_ID, USER, MODERATOR, ADMIN, NOW)

    # Смена роли — "changed": created_at сохраняется, added_by обновляется.
    assert await store.set_role(CHAT_ID, USER, AUDITOR, added_by=999, now=NOW + 9) == "changed"
    assert await _fetch(db, CHAT_ID, USER) == (CHAT_ID, USER, AUDITOR, 999, NOW)


async def test_sqlite_unknown_role_rejected_without_row(db: aiosqlite.Connection) -> None:
    store = StaffRepository(db)
    with pytest.raises(ValueError):
        await store.set_role(CHAT_ID, USER, "admin", now=NOW)
    assert await store.get_role(CHAT_ID, USER) is None


async def test_sqlite_remove_true_once(db: aiosqlite.Connection) -> None:
    store = StaffRepository(db)
    await store.set_role(CHAT_ID, USER, MODERATOR, now=NOW)
    assert await store.remove(CHAT_ID, USER) is True
    assert await store.remove(CHAT_ID, USER) is False
    assert await store.get_role(CHAT_ID, USER) is None


async def test_sqlite_list_order_and_chat_scope(db: aiosqlite.Connection) -> None:
    store = StaffRepository(db)
    await store.set_role(CHAT_ID, 3, MODERATOR, now=NOW)
    await store.set_role(CHAT_ID, 1, MODERATOR, now=NOW)
    await store.set_role(CHAT_ID, 2, AUDITOR, now=NOW + 1)
    await store.set_role(OTHER_CHAT, 9, MODERATOR, now=NOW)

    members = await store.list(CHAT_ID)
    assert [m.user_id for m in members] == [2, 1, 3]
    assert [m.role for m in members] == [AUDITOR, MODERATOR, MODERATOR]
    assert [m.user_id for m in await store.list(OTHER_CHAT)] == [9]


async def test_repository_is_structural_port(db: aiosqlite.Connection) -> None:
    repo = StaffRepository(conn=db)
    assert repo.conn is db
    assert isinstance(repo, StaffStore)
    assert await repo.set_role(CHAT_ID, USER, AUDITOR, now=NOW) == "added"
    assert await repo.get_role(CHAT_ID, USER) == AUDITOR
    assert (await repo.list(CHAT_ID))[0].role == AUDITOR
    assert await repo.remove(CHAT_ID, USER) is True


async def test_staff_access_accepts_store_or_none(db: aiosqlite.Connection) -> None:
    assert await staff_access(None, CHAT_ID, USER) == Access.ALL
    await StaffRepository(db).set_role(CHAT_ID, USER, MODERATOR, now=NOW)
    assert await staff_access(db, CHAT_ID, USER) == Access.MODERATOR
    assert await staff_access(db, CHAT_ID, 123456789) == Access.ALL
    assert await staff_access(StaffRepository(db), CHAT_ID, USER) == Access.MODERATOR


@pytest.mark.skipif(not pg_support.available(), reason="SHIELD_PG_DSN is not set")
async def test_pg_parity_with_sqlite(db: aiosqlite.Connection) -> None:
    if pg_support.driver_kind() != "asyncpg":
        pytest.skip("asyncpg is required for PgStaffStore parity")

    import asyncpg

    from app.db.pg.staff import PgStaffStore

    conn = await asyncpg.connect(pg_support.PG_DSN)
    try:
        await conn.execute("TRUNCATE staff RESTART IDENTITY CASCADE")
        for store in (StaffRepository(db), PgStaffStore(conn)):
            assert await store.get_role(CHAT_ID, USER) is None
            assert (
                await store.set_role(CHAT_ID, USER, MODERATOR, added_by=ADMIN, now=NOW) == "added"
            )
            assert await store.get_role(CHAT_ID, USER) == MODERATOR
            assert (
                await store.set_role(CHAT_ID, USER, MODERATOR, added_by=999, now=NOW + 5) == "same"
            )
            member = (await store.list(CHAT_ID))[0]
            assert (member.role, member.added_by, member.created_at) == (MODERATOR, ADMIN, NOW)

            assert (
                await store.set_role(CHAT_ID, USER, AUDITOR, added_by=999, now=NOW + 9) == "changed"
            )
            members = await store.list(CHAT_ID)
            assert len(members) == 1
            assert (members[0].role, members[0].added_by, members[0].created_at) == (
                AUDITOR,
                999,
                NOW,
            )
            assert await store.remove(CHAT_ID, USER) is True
            assert await store.remove(CHAT_ID, USER) is False
            assert await store.get_role(CHAT_ID, USER) is None
            with pytest.raises(ValueError):
                await store.set_role(CHAT_ID, USER, "admin", now=NOW)
            assert await store.get_role(CHAT_ID, USER) is None

        # PgStaffStore инъектируется напрямую как StaffStore (без SQLite-фасада).
        pg = PgStaffStore(conn)
        assert isinstance(pg, StaffStore)
        await pg.set_role(CHAT_ID, USER, MODERATOR, now=NOW)
        assert await staff_access(pg, CHAT_ID, USER) == Access.MODERATOR
    finally:
        await conn.close()


class _FakeTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeConn:
    """Сценарий ``asyncpg``-соединения: ответы на SELECT FOR UPDATE и INSERT."""

    def __init__(self, roles: list[str | None], inserts: list[int | None]) -> None:
        self._roles = list(roles)
        self._inserts = list(inserts)
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    async def fetchval(self, query: str, *args: object) -> object:
        if "INSERT INTO staff" in query:
            return self._inserts.pop(0)
        if "FOR UPDATE" in query:
            return self._roles.pop(0)
        raise AssertionError(f"unexpected query: {query}")

    async def execute(self, query: str, *args: object) -> None:
        self.executed.append((" ".join(query.split()), args))


async def test_pg_set_role_retries_conflict_branch() -> None:
    """Ряд вставили между SELECT и INSERT: conflict -> повторный SELECT, не 'changed' вслепую."""
    pytest.importorskip("asyncpg")
    from app.db.pg.staff import PgStaffStore

    conn = _FakeConn(roles=[None, MODERATOR], inserts=[None])
    assert await PgStaffStore(conn).set_role(CHAT_ID, USER, AUDITOR, added_by=ADMIN, now=NOW) == (
        "changed"
    )
    assert conn.executed == [
        (
            "UPDATE staff SET role = $3, added_by = $4 WHERE chat_id = $1 AND user_id = $2",
            (CHAT_ID, USER, AUDITOR, ADMIN),
        )
    ]


async def test_pg_set_role_absent_row_is_added_not_changed() -> None:
    """Конкурентный remove до чтения: ряда нет -> INSERT и 'added', а не 'changed'."""
    pytest.importorskip("asyncpg")
    from app.db.pg.staff import PgStaffStore

    conn = _FakeConn(roles=[None], inserts=[1])
    assert await PgStaffStore(conn).set_role(CHAT_ID, USER, MODERATOR, now=NOW) == "added"
    assert conn.executed == []


@pytest.mark.skipif(not pg_support.available(), reason="SHIELD_PG_DSN is not set")
async def test_pg_set_role_after_concurrent_delete_is_added() -> None:
    """Ряд удалён конкурентной транзакцией до блокировки: set_role возвращает 'added'."""
    import asyncio

    import asyncpg

    from app.db.pg.staff import PgStaffStore

    if pg_support.driver_kind() != "asyncpg":
        pytest.skip("asyncpg is required for PgStaffStore race branch")

    conn_a = await asyncpg.connect(pg_support.PG_DSN)
    conn_b = await asyncpg.connect(pg_support.PG_DSN)
    try:
        await conn_a.execute("TRUNCATE staff RESTART IDENTITY CASCADE")
        await conn_a.execute(
            """
            INSERT INTO staff(chat_id, user_id, role, added_by, created_at)
            VALUES ($1, $2, $3, $4, $5)
            """,
            CHAT_ID,
            USER,
            MODERATOR,
            ADMIN,
            NOW,
        )
        tx = conn_a.transaction()
        await tx.start()
        await conn_a.execute("DELETE FROM staff WHERE chat_id = $1 AND user_id = $2", CHAT_ID, USER)
        task = asyncio.create_task(
            PgStaffStore(conn_b).set_role(CHAT_ID, USER, MODERATOR, added_by=ADMIN, now=NOW + 1)
        )
        await asyncio.sleep(0.05)  # B ждёт блокировку удаляемого ряда
        await tx.commit()
        assert await asyncio.wait_for(task, timeout=5) == "added"
        assert await PgStaffStore(conn_b).get_role(CHAT_ID, USER) == MODERATOR
    finally:
        await conn_a.close()
        await conn_b.close()


@pytest.mark.skipif(not pg_support.available(), reason="SHIELD_PG_DSN is not set")
async def test_pg_set_role_and_remove_are_atomic() -> None:
    import asyncio

    import asyncpg

    from app.db.pg.staff import PgStaffStore

    if pg_support.driver_kind() != "asyncpg":
        pytest.skip("asyncpg is required for PgStaffStore atomicity")

    pool = await asyncpg.create_pool(pg_support.PG_DSN, min_size=1, max_size=8)
    try:
        await pool.execute("TRUNCATE staff RESTART IDENTITY CASCADE")
        store = PgStaffStore(pool)

        outcomes = await asyncio.gather(
            *(store.set_role(CHAT_ID, USER, MODERATOR, added_by=ADMIN, now=NOW) for _ in range(12))
        )
        assert outcomes.count("added") == 1
        assert outcomes.count("same") == 11
        total = await pool.fetchval(
            "SELECT COUNT(*) FROM staff WHERE chat_id = $1 AND user_id = $2",
            CHAT_ID,
            USER,
        )
        assert total == 1

        deleted = await asyncio.gather(*(store.remove(CHAT_ID, USER) for _ in range(12)))
        assert deleted.count(True) == 1
        assert deleted.count(False) == 11
    finally:
        await pool.close()
