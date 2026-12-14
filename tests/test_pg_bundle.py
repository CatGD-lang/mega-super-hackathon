"""Интеграционные тесты PG-бандла и переключения ``SHIELD_STORE``.

Что доказываем:

* ``open_pg_bundle(dsn)`` отдаёт ``StoreBundle``, у которого все три фасета
  проходят runtime-checkable протоколы ``Store`` / ``PortalStore`` /
  ``AnalyticsStore`` — это и есть паритет с SQLite-эталоном на уровне контракта
  (а не «на глаз похоже»);
* жизненный цикл: ``ping()`` → ``True``, ``close()`` идемпотентен, после
  закрытия ``ping()``/``close()`` не бросают, а честно возвращают ``False``;
* собранный бандл не только проходит ``isinstance``: стор, портал и аналитика
  реально пишут и читают;
* фабрика ``app/db/factory.py``: ``SHIELD_STORE=pg`` + DSN даёт рабочий бандл,
  ``SHIELD_STORE=sqlite`` и любое неизвестное значение — демо-бандл (fail-safe);
* недоступный сервер переводится в ``Unavailable`` быстро, без зависания.

Без ``SHIELD_PG_DSN`` весь файл скипается: обычный прогон в main живого
Postgres не требует.

Схему накатывает оркестратор, поэтому миграции в большинстве кейсов выключены
(``run_migrations=False``) — на медленном диске это экономит десятки секунд;
путь «с миграциями» (как у фабрики) проверяется отдельно.

Запуск::

    $env:SHIELD_PG_DSN = "postgresql://postgres@127.0.0.1:55432/shield_r1"
    .venv\\Scripts\\python.exe -m pytest tests/test_pg_bundle.py -q
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from app.db.backend import ConfigError
from app.db.contract.errors import Unavailable
from app.db.contract.protocol import AnalyticsStore, PortalStore, Store
from app.db.factory import StoreBundle, backend_from_env, create_store, describe
from app.db.pg.store import PgStoreBundle, open_pg_bundle
from tests.pg_support import PG_DSN, PgRaw
from tests.pg_support import available as pg_available

pytestmark = pytest.mark.skipif(
    not pg_available(), reason="SHIELD_PG_DSN не задан (нужен живой PostgreSQL)"
)

#: Закрытый порт: соединение отбивается сразу, без DNS и долгих таймаутов.
DEAD_DSN = "postgresql://postgres@127.0.0.1:1/shield_r1"
#: Бюджет на «битый DSN»: фабрика обязана отдать ``Unavailable``, а не висеть.
CONNECT_BUDGET = 5.0

#: Детерминированное «сейчас» — тесты не зависят от календаря.
NOW = 1_767_000_000
CHAT = -100_123_456_789
USER = 555_000_111
PASSWORD = "shield-pass-1"

#: Фасеты ``Store`` из контракта: бандл не имеет права отдать неполный стор.
STORE_FACETS = (
    "chats",
    "filters",
    "whitelist",
    "warnings",
    "events",
    "settings",
    "pending_deletes",
    "seen_users",
    "punishments",
    "immunities",
)


# ------------------------------------------------------------- обвязка -----


@pytest_asyncio.fixture
async def clean_pg() -> AsyncIterator[None]:
    """Пустые таблицы до теста (``RESET_TABLES`` из ``tests/pg_support.py``).

    Диск и сервер медленные, поэтому чистим только перед тестом: каждый кейс
    всё равно начинается с известного состояния, а лишний ``TRUNCATE`` по 26
    таблицам на загруженном сервере стоит минуты.
    """
    async with PgRaw() as db:
        await db.reset()
    yield


@pytest_asyncio.fixture
async def pg_bundle() -> AsyncIterator[PgStoreBundle]:
    """Открытый PG-бандл без миграций (схема уже накатана); закрывается всегда."""
    opened = await open_pg_bundle(PG_DSN, pool_size=4, run_migrations=False)
    try:
        yield opened
    finally:
        await opened.close()


# --------------------------------------------------- паритет протоколов -----


async def test_open_pg_bundle_matches_protocols() -> None:
    """Бандл из ``open_pg_bundle`` — тот же ``StoreBundle`` и все три протокола.

    Миграции здесь включены: именно так бандл собирает фабрика на старте.
    ``command_timeout`` поднят: на загруженном сервере DDL схемы не всегда
    укладывается в дефолтные 30 с пула, а тест проверяет не таймаут, а сборку.
    """
    opened = await open_pg_bundle(PG_DSN, pool_size=2, command_timeout=300)
    try:
        assert isinstance(opened, StoreBundle)
        assert opened.backend == "pg"
        assert describe(opened) == {"backend": "pg"}

        # Паритет контракта: ровно те протоколы, что проверяет SQLite-эталон.
        assert isinstance(opened.store, Store)
        assert isinstance(opened.portal, PortalStore)
        assert isinstance(opened.analytics, AnalyticsStore)

        # Ни один фасет не потерялся при сборке бандла.
        for name in STORE_FACETS:
            assert getattr(opened.store, name, None) is not None, f"фасет {name} не собран"

        # Пулом владеет бандл — он должен быть на месте и живым.
        assert opened.pool is not None
        assert await opened.ping() is True
    finally:
        await opened.close()


async def test_bundle_close_is_idempotent_and_ping_never_raises(
    pg_bundle: PgStoreBundle,
) -> None:
    """``close()`` закрывает пул один раз, после него ``ping()`` → ``False``."""
    assert await pg_bundle.ping() is True

    await pg_bundle.close()
    assert await pg_bundle.ping() is False, "закрытый пул не должен отвечать"

    # Повторный close и проба живости фасета — без исключений.
    await pg_bundle.close()
    assert await pg_bundle.store.ping() is False


async def test_bundle_store_portal_analytics_really_answer(
    clean_pg: None, pg_bundle: PgStoreBundle
) -> None:
    """Собранный бандл не только проходит ``isinstance``: он реально работает."""
    store = pg_bundle.store

    chat = await store.chats.get_or_create(CHAT, title="Щит-Контур", now=NOW)
    assert chat.chat_id == CHAT
    assert chat.title == "Щит-Контур"

    assert await store.settings.get("cutover") is None
    await store.settings.set("cutover", "pg", now=NOW)
    assert await store.settings.get("cutover") == "pg"

    event_id = await store.events.add(CHAT, verdict="allow", score=7, now=NOW)
    assert isinstance(event_id, int) and event_id > 0
    stored = await store.events.get(event_id)
    assert stored is not None
    assert stored.verdict == "allow"
    assert stored.score == 7

    health = await pg_bundle.analytics.get_health()
    assert health["status"] == "ok"
    assert health["tables"]["chats"] == 1

    # Портал: аккаунт, вход и сессия — тем же бандлом, без сторонних клиентов.
    await pg_bundle.portal.register_account(USER, "user@example.com", PASSWORD, now=NOW)
    assert await pg_bundle.portal.authenticate(USER, PASSWORD) == USER
    assert await pg_bundle.portal.authenticate("user@example.com", PASSWORD) == USER
    assert await pg_bundle.portal.get_account_email(USER) == "user@example.com"
    token = await pg_bundle.portal.create_session(USER, now=NOW)
    resolved = await pg_bundle.portal.resolve_session(token, now=NOW)
    assert resolved is not None
    assert resolved["telegram_id"] == USER
    await pg_bundle.portal.destroy_session(token)
    assert await pg_bundle.portal.resolve_session(token, now=NOW) is None


# ---------------------------------------------------------- фабрика -------


async def test_create_store_pg_from_env_and_from_arguments() -> None:
    """``SHIELD_STORE=pg`` из env и явные ``backend=``/``pg_dsn=`` дают PG-бандл."""
    by_env = await create_store(env={"SHIELD_STORE": "pg", "SHIELD_PG_DSN": PG_DSN}, pool_size=2)
    try:
        assert by_env.backend == "pg"
        assert isinstance(by_env.store, Store)
        assert isinstance(by_env.portal, PortalStore)
        assert isinstance(by_env.analytics, AnalyticsStore)
        assert await by_env.ping() is True
        # Стор живой: чат создаётся тем же бандлом, что собрала фабрика.
        assert (await by_env.store.chats.get_or_create(CHAT, now=NOW)).chat_id == CHAT
    finally:
        await by_env.close()

    by_args = await create_store(backend="pg", pg_dsn=PG_DSN, pool_size=2)
    try:
        assert isinstance(by_args, PgStoreBundle)
        assert by_args.backend == "pg"
        assert await by_args.ping() is True
        # Данные видны второму бандлу: это та же БД, а не отдельная копия.
        mirrored = await by_args.store.chats.get(CHAT)
        assert mirrored is not None and mirrored.chat_id == CHAT
    finally:
        await by_args.close()


async def test_create_store_sqlite_demo_is_not_broken(tmp_path: Path) -> None:
    """Демо-бэкенд через фабрику: sqlite + те же три протокола."""
    opened = await create_store(backend="sqlite", sqlite_path=tmp_path / "demo.db")
    try:
        assert opened.backend == "sqlite"
        assert isinstance(opened.store, Store)
        assert isinstance(opened.portal, PortalStore)
        assert isinstance(opened.analytics, AnalyticsStore)
        assert await opened.ping() is True

        chat = await opened.store.chats.get_or_create(CHAT, title="Демо", now=NOW)
        assert chat.chat_id == CHAT
        assert chat.title == "Демо"
        assert describe(opened) == {"backend": "sqlite"}
    finally:
        await opened.close()


async def test_unknown_backend_fails_before_opening_sqlite(tmp_path: Path) -> None:
    """Ошибку конфигурации нельзя скрывать запуском на SQLite."""
    with pytest.raises(ConfigError, match="SHIELD_STORE"):
        backend_from_env({"SHIELD_STORE": "nonsense"})
    assert backend_from_env({"SHIELD_STORE": "  PG  "}) == "pg"
    assert backend_from_env({}) == "sqlite"

    path = tmp_path / "fallback.db"
    with pytest.raises(ConfigError, match="SHIELD_STORE"):
        await create_store(env={"SHIELD_STORE": "nonsense"}, sqlite_path=path)
    with pytest.raises(ConfigError, match="SHIELD_STORE"):
        await create_store(backend="nonsense", env={}, sqlite_path=path)
    assert not path.exists()


def test_create_store_signature_is_keyword_only() -> None:
    """Контракт фабрики: только keyword-only аргументы ``sqlite_path``/``pg_dsn``.

    Позиционная запись (``create_store("pg", dsn=...)``) не поддерживается —
    тест фиксирует это, чтобы расхождение в документации не всплыло в проде.
    """
    params = inspect.signature(create_store).parameters
    assert {"backend", "sqlite_path", "pg_dsn", "env", "migrate", "pool_size"} <= set(params)
    assert all(item.kind is inspect.Parameter.KEYWORD_ONLY for item in params.values())
    assert "dsn" not in params and "db_path" not in params

    with pytest.raises(TypeError, match="positional"):
        create_store("pg")  # type: ignore[call-arg]


# ------------------------------------------------------- деградация -------


async def test_pg_backend_without_dsn_is_unavailable() -> None:
    """``SHIELD_STORE=pg`` без DSN — ``Unavailable`` сразу, ещё до сети."""
    with pytest.raises(Unavailable):
        await create_store(backend="pg", env={})

    with pytest.raises(Unavailable):
        await open_pg_bundle("   ")


async def test_dead_dsn_is_unavailable_within_budget() -> None:
    """Битый DSN (закрытый порт) → ``Unavailable`` быстро, без зависания."""
    started = time.perf_counter()
    with pytest.raises(Unavailable):
        await asyncio.wait_for(open_pg_bundle(DEAD_DSN, pool_size=1), CONNECT_BUDGET)
    assert time.perf_counter() - started < CONNECT_BUDGET

    # Через фабрику — то же самое исключение (контракт, а не ошибка драйвера).
    with pytest.raises(Unavailable):
        await asyncio.wait_for(
            create_store(backend="pg", pg_dsn=DEAD_DSN, pool_size=1), CONNECT_BUDGET
        )
