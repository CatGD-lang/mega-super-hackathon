"""PostgreSQL-реализация узкого фасета ``incident_texts``.

Схема — ``db/pg/schema.sql``: ``event_id`` BIGINT PRIMARY KEY (логическая
ссылка на ``events(id)`` без FK), ``chat_id``, ``text`` NOT NULL,
``created_at`` BIGINT (unix-секунды) и индекс ``idx_incident_texts_created``.

Организационно-партиционные детали:

* ``events`` партиционирована по ``created_at``, а ``incident_texts`` —
  обычная таблица. У неё нет ``org_id`` и месячных партиций, поэтому срок
  хранения считается глобально по ``created_at`` (настройка
  ``incident_text_retention_days``, по умолчанию 30 дней). Org-скоуп сюда не
  добавляем: схема его не хранит, а тексты читаются только по ``event_id``;
* ``event_id`` не проверяется внешним ключом: строка события могла уже выпасть
  из старой партиции, а текст ещё жив. INSERT не должен зависеть от наличия
  события в ``events`` (в SQLite FK есть — это осознанная разница схем).

Поведение записи совпадает с SQLite-эталоном там, где это безопасно: upsert по
``event_id`` (повторное сохранение перезаписывает текст и ``created_at``),
тексты обрезаются до ``TEXT_LIMIT``, пустые не хранятся, время не берётся из
``now()`` (``now`` приходит аргументом, иначе — из ``clock``).

Ретеншен на целевом масштабе НЕ делается на каждом обращении: ``save`` — это
ровно один UPSERT, ``get`` отсекает просроченное фильтром TTL по ``created_at``
(``created_at >= now - retention``) и ничего не удаляет, а глобальный ``DELETE``
живёт только в отдельной явной операции :meth:`PgIncidentTextStore.purge`.

Оркестрация: ``purge`` должна вызываться планировщиком (суточная чистка и т.п.),
а не ``save``/``get``. Пока чистку не подключили — PG-бэкенд ``incident_texts``
в production не включаем: без неё просроченные тексты только фильтруются на
чтении, но не удаляются физически. SQLite-эталон при этом сохраняет прежнюю
семантику (чистит перед обращением) — её не трогаем.

Пул — ``asyncpg.Pool`` либо одно ``Connection``; владелец — оркестратор
(``open_pg_bundle``), поэтому отдельного ``close`` нет.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from app.db.contract.errors import Unavailable
from app.db.incident_text_store import (
    RETENTION_SETTING,
    clip_text,
    retention_seconds,
)

log = logging.getLogger(__name__)

SAVE_SQL = """
INSERT INTO incident_texts(event_id, chat_id, text, created_at)
VALUES ($1, $2, $3, $4)
ON CONFLICT (event_id) DO UPDATE SET
    text = EXCLUDED.text,
    created_at = EXCLUDED.created_at
RETURNING 1
"""

GET_SQL = """
SELECT text FROM incident_texts
WHERE event_id = $1 AND created_at >= $2
"""

PURGE_SQL = """
WITH purged AS (
    DELETE FROM incident_texts WHERE created_at < $1 RETURNING 1
)
SELECT COUNT(*) FROM purged
"""

RETENTION_SQL = "SELECT value FROM settings WHERE key = $1"


def _wrap(what: str, exc: BaseException) -> BaseException:
    """Ошибка драйвера -> ``Unavailable`` (сеть/пул) или ``RuntimeError``."""
    if isinstance(exc, (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError)):
        return Unavailable(f"incident_texts: не удалось {what}: {exc}")
    return RuntimeError(f"incident_texts: не удалось {what} ({type(exc).__name__}): {exc}")


class PgIncidentTextStore:
    """``incident_texts`` в PostgreSQL: upsert, чтение и ретеншен.

    Интерфейс совпадает с :class:`app.db.incident_text_store.IncidentTextFacet`,
    поэтому его можно передать в ``QueueService(texts=...)`` и в хук
    ``store_incident_text`` без ветвления по бэкенду.
    """

    def __init__(
        self,
        pool: Any,
        *,
        retention_days: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.pool = pool
        #: Явный срок важнее настройки ``settings`` (как в SQLite-эталоне).
        self.retention_days = retention_days
        self.clock = clock

    # ----------------------------------------------------------- plumbing --

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        """Соединение из пула (``pool.acquire``) либо само переданное соединение."""
        acquire = getattr(self.pool, "acquire", None)
        if acquire is None:
            yield self.pool
            return
        async with acquire() as conn:
            yield conn

    def _now(self, now: int | None) -> int:
        return int(self.clock()) if now is None else int(now)

    async def _fetchval(self, what: str, sql: str, *params: Any) -> Any:
        try:
            async with self._connection() as conn:
                return await conn.fetchval(sql, *params)
        except Exception as exc:  # noqa: BLE001 - наружу отдаём только контекст
            raise _wrap(what, exc) from exc

    # ------------------------------------------------------------ ретеншен --

    async def retention(self) -> int:
        """Срок хранения: явный параметр, иначе настройка, иначе 30 дней."""
        days = self.retention_days
        if days is None:
            try:
                value = await self._fetchval(
                    "прочитать срок хранения", RETENTION_SQL, RETENTION_SETTING
                )
            except (Unavailable, RuntimeError):
                # Настройка недоступна — работаем на безопасном дефолте,
                # а не роняем запись текста.
                log.warning("incident_texts: не удалось прочитать %s", RETENTION_SETTING)
                value = None
            try:
                days = int(value) if value is not None else None
            except (TypeError, ValueError):
                days = None
        return retention_seconds(days)

    async def purge(self, *, now: int | None = None) -> int:
        """Явная чистка: удалить тексты старше срока хранения; сколько удалено.

        Это единственное место с глобальным ``DELETE``. Запускать её должен
        планировщик (orchestration), а не ``save``/``get``.
        """
        border = self._now(now) - await self.retention()
        deleted = await self._fetchval("удалить просроченные тексты", PURGE_SQL, border)
        return int(deleted or 0)

    # ------------------------------------------------------------ запись/чтение --

    async def save(self, event_id: int, chat_id: int, text: str, *, now: int | None = None) -> bool:
        """Сохранить текст события одним UPSERT (обрезанный до ``TEXT_LIMIT``).

        Никакой чистки здесь нет: глобальный ``DELETE`` — отдельная операция
        :meth:`purge`, иначе каждая запись сканировала бы всю таблицу.
        """
        body = clip_text(text)
        if not body:
            return False
        timestamp = self._now(now)
        row = await self._fetchval(
            "сохранить текст инцидента", SAVE_SQL, event_id, chat_id, body, timestamp
        )
        return row is not None

    async def get(self, event_id: int, *, now: int | None = None) -> str | None:
        """Текст события, если он ещё жив.

        Просроченное не удаляется, а отсекается фильтром TTL по ``created_at``
        (``>= now - retention``): чтение — один индексный SELECT без глобального
        ``DELETE``. Физическую чистку выполняет только :meth:`purge`.
        """
        border = self._now(now) - await self.retention()
        value = await self._fetchval("прочитать текст инцидента", GET_SQL, event_id, border)
        return None if value is None else str(value)


__all__ = ["GET_SQL", "PgIncidentTextStore", "PURGE_SQL", "RETENTION_SQL", "SAVE_SQL"]
