"""Идемпотентность Telegram-апдейтов по паре ``(bot_id, update_id)``.

Приём через webhook подразумевает повторные доставки: Telegram повторяет
запрос, если не дождался ``2xx``, а сеть любит дублировать POST. Обрабатывать
один и тот же апдейт дважды нельзя (двойные наказания, двойные уведомления).

Контракт простой: ``check_and_mark`` за один атомарный шаг проверяет, видели
ли мы апдейт, и, если нет, помечает его. ``True`` — апдейт новый, ``False`` —
уже обработан. TTL задаёт срок памяти: спустя него запись считается
просроченной и тот же ``update_id`` снова пройдёт (защита от роста таблицы).

Три реализации: память (``MemoryDedup``), SQL поверх любого async-соединения
(``SqlDedup``: aiosqlite и asyncpg-обёртки с совместимым интерфейсом) и
PostgreSQL через пул asyncpg (``PgDedup``) — последняя делает проверку и отметку
одним запросом, без лишнего round-trip и без явного ``COMMIT`` на апдейт.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger(__name__)


@runtime_checkable
class DedupStore(Protocol):
    """Хранилище отметок об обработанных апдейтах."""

    async def check_and_mark(
        self,
        bot_id: int,
        update_id: int,
        *,
        ttl: float,
        now: float | None = None,
    ) -> bool:
        """True — апдейт новый (и атомарно помечен), False — уже видели."""
        ...

    async def unmark(self, bot_id: int, update_id: int) -> None:
        """Снять отметку: апдейт не удалось поставить в очередь (backpressure)."""
        ...


class MemoryDedup:
    """Дедупликация в оперативной памяти: пара -> момент истечения.

    Подходит для одного процесса и тестов. Записи чистятся лениво, чтобы
    скан словаря не выполнялся на каждом апдейте: просроченные всё равно не
    считаются повторами, чистка нужна только ради памяти.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        purge_interval: float = 60.0,
    ) -> None:
        self.clock = clock
        self.purge_interval = purge_interval
        self._seen: dict[tuple[int, int], float] = {}
        self._last_purge = 0.0

    async def check_and_mark(
        self,
        bot_id: int,
        update_id: int,
        *,
        ttl: float,
        now: float | None = None,
    ) -> bool:
        moment = self.clock() if now is None else now
        self._maybe_purge(moment)

        key = (bot_id, update_id)
        expires_at = self._seen.get(key)
        if expires_at is not None and expires_at > moment:
            return False

        # ttl <= 0 фактически отключает память: отметка живёт нулевой срок.
        self._seen[key] = moment + ttl if ttl > 0 else moment
        return True

    async def unmark(self, bot_id: int, update_id: int) -> None:
        """Снять отметку (откат, если апдейт не удалось поставить в очередь)."""
        self._seen.pop((bot_id, update_id), None)

    def _maybe_purge(self, now: float) -> None:
        if now - self._last_purge < self.purge_interval:
            return
        self._last_purge = now
        self.purge(now)

    def purge(self, now: float | None = None) -> int:
        """Удалить просроченные отметки, вернуть их количество."""
        if not self._seen:
            return 0
        moment = self.clock() if now is None else now
        expired = [key for key, expires_at in self._seen.items() if expires_at <= moment]
        for key in expired:
            del self._seen[key]
        return len(expired)

    def __len__(self) -> int:
        return len(self._seen)


class SqlDedup:
    """Дедупликация на таблице ``update_dedup`` (см. ``db/pg/schema.sql``).

    Колонки: ``bot_id``, ``update_id``, ``created_at`` (unix-секунды), первичный
    ключ ``(bot_id, update_id)``. Атомарность даёт сам INSERT:

    * sqlite: ``INSERT OR IGNORE`` + ``cursor.rowcount`` (1 — вставили, 0 — уже было);
    * postgres: ``INSERT ... ON CONFLICT DO NOTHING ... RETURNING`` (строка — вставили).

    Диалект выбирается по стилю плейсхолдера: ``"?"`` — sqlite, иначе (``"$1"``)
    — postgres. Просроченная (старше TTL) запись удаляется перед вставкой, так
    что тот же ``update_id`` снова считается новым.
    """

    def __init__(
        self,
        conn: object,
        placeholder: str = "?",
        *,
        clock: Callable[[], float] = time.time,
        commit_every: int = 1,
    ) -> None:
        self.conn = conn
        self.placeholder = placeholder
        self.clock = clock
        self._sqlite = placeholder == "?"
        # Батч-коммит: на каждый апдейт COMMIT — это fsync, дорого на потоке
        # в тысячи rps. ``commit_every=N`` копит отметки и фиксирует пачкой;
        # окно потери при жёстком падении — до N отметок (Telegram их повторит,
        # обработка идемпотентна). Для SQLite оставляем 1: открытая запись
        # держит блокировку базы. ``unmark`` и ``flush`` фиксируют всегда.
        self.commit_every = max(1, commit_every)
        self._pending = 0

    def _q(self, index: int) -> str:
        """Плейсхолдер для ``index``-го параметра (1-based)."""
        if self._sqlite:
            return self.placeholder
        return f"${index}"

    def _now(self, now: float | None) -> int:
        return int(self.clock() if now is None else now)

    async def check_and_mark(
        self,
        bot_id: int,
        update_id: int,
        *,
        ttl: float,
        now: float | None = None,
    ) -> bool:
        created_at = self._now(now)

        # Просроченную запись этого ключа убираем, чтобы она не блокировала
        # вставку: иначе повтор после TTL навсегда остался бы «дубликатом».
        if ttl > 0:
            await self.conn.execute(
                "DELETE FROM update_dedup "
                f"WHERE bot_id = {self._q(1)} AND update_id = {self._q(2)} "
                f"AND created_at < {self._q(3)}",
                (bot_id, update_id, created_at - int(ttl)),
            )

        if self._sqlite:
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO update_dedup(bot_id, update_id, created_at) "
                f"VALUES ({self._q(1)}, {self._q(2)}, {self._q(3)})",
                (bot_id, update_id, created_at),
            )
            is_new = cur.rowcount > 0
        else:
            cur = await self.conn.execute(
                "INSERT INTO update_dedup(bot_id, update_id, created_at) "
                f"VALUES ({self._q(1)}, {self._q(2)}, {self._q(3)}) "
                "ON CONFLICT (bot_id, update_id) DO NOTHING "
                "RETURNING bot_id",
                (bot_id, update_id, created_at),
            )
            is_new = await cur.fetchone() is not None

        await self._maybe_commit()
        return is_new

    async def _maybe_commit(self, *, force: bool = False) -> None:
        """Зафиксировать транзакцию: сразу (force) или раз в ``commit_every``."""
        self._pending += 1
        if force or self._pending >= self.commit_every:
            await self.conn.commit()
            self._pending = 0

    async def flush(self) -> None:
        """Дописать накопленные отметки (вызывать на остановке сервиса)."""
        if self._pending:
            await self.conn.commit()
            self._pending = 0

    async def unmark(self, bot_id: int, update_id: int) -> None:
        """Снять отметку (откат, если апдейт не удалось поставить в очередь)."""
        await self.conn.execute(
            f"DELETE FROM update_dedup WHERE bot_id = {self._q(1)} AND update_id = {self._q(2)}",
            (bot_id, update_id),
        )
        await self._maybe_commit(force=True)


class PgDedup:
    """Дедупликация на ``update_dedup`` поверх пула asyncpg: один round-trip.

    Отличие от :class:`SqlDedup`: нет отдельного ``DELETE`` просроченной строки и
    нет явных транзакций. Проверка и отметка слиты в один запрос
    ``INSERT ... ON CONFLICT DO UPDATE ... WHERE ... RETURNING``; он атомарен сам
    по себе, а фиксацию делает asyncpg (вне транзакции каждая команда — своя
    транзакция, то есть ровно один fsync на апдейт вместо «DELETE + INSERT +
    COMMIT»).

    Условие ``update_dedup.created_at < EXCLUDED.created_at - $4`` (``$4 = ttl``)
    читается так: отметку перезаписываем и апдейт считаем новым только если
    прежняя запись старше TTL. Иначе ``ON CONFLICT`` ничего не обновляет,
    ``RETURNING`` не отдаёт строку — это дубликат внутри TTL.

    ``ttl <= 0`` отключает память: отметка перезаписывается безусловно, поэтому
    тот же апдейт всегда считается новым.

    Любая ошибка драйвера заворачивается в ``RuntimeError`` с контекстом и
    исходной причиной в ``__cause__``: на ingress молча терять апдейты нельзя,
    а по сообщению должно быть видно, что упала именно дедупликация.
    """

    #: Отметка с TTL: вставка или перезапись просроченной отметки.
    INSERT_WITH_TTL = (
        "INSERT INTO update_dedup(bot_id, update_id, created_at) "
        "VALUES ($1, $2, $3) "
        "ON CONFLICT (bot_id, update_id) DO UPDATE SET created_at = EXCLUDED.created_at "
        "WHERE update_dedup.created_at < EXCLUDED.created_at - $4 "
        "RETURNING bot_id"
    )
    #: TTL <= 0 (память отключена): перезапись безусловная, апдейт всегда новый.
    INSERT_NO_TTL = (
        "INSERT INTO update_dedup(bot_id, update_id, created_at) "
        "VALUES ($1, $2, $3) "
        "ON CONFLICT (bot_id, update_id) DO UPDATE SET created_at = EXCLUDED.created_at "
        "RETURNING bot_id"
    )
    DELETE_ONE = "DELETE FROM update_dedup WHERE bot_id = $1 AND update_id = $2"

    def __init__(self, pool: Any, *, clock: Callable[[], float] = time.time) -> None:
        # Тип пула намеренно не сужаем до ``asyncpg.Pool``: нужны только
        # ``fetchrow``/``execute``, поэтому тесты подставляют фейк без asyncpg.
        self.pool = pool
        self.clock = clock

    async def check_and_mark(
        self,
        bot_id: int,
        update_id: int,
        *,
        ttl: float,
        now: float | None = None,
    ) -> bool:
        """True — апдейт новый (и атомарно помечен), False — уже видели."""
        created_at = int(self.clock() if now is None else now)
        try:
            if ttl > 0:
                row = await self.pool.fetchrow(
                    self.INSERT_WITH_TTL, bot_id, update_id, created_at, int(ttl)
                )
            else:
                row = await self.pool.fetchrow(self.INSERT_NO_TTL, bot_id, update_id, created_at)
        except Exception as exc:  # noqa: BLE001 - оборачиваем, но не глотаем
            raise self._failure("проверка update_dedup", exc) from exc
        if row is None:
            return False
        log.debug("pg dedup: новый апдейт bot_id=%s update_id=%s", bot_id, update_id)
        return True

    async def unmark(self, bot_id: int, update_id: int) -> None:
        """Снять отметку (откат, если апдейт не удалось поставить в очередь)."""
        try:
            await self.pool.execute(self.DELETE_ONE, bot_id, update_id)
        except Exception as exc:  # noqa: BLE001 - оборачиваем, но не глотаем
            raise self._failure("снятие отметки update_dedup", exc) from exc

    @staticmethod
    def _failure(action: str, exc: BaseException) -> RuntimeError:
        """Понятная ошибка с контекстом; исходное исключение — в ``__cause__``."""
        return RuntimeError(f"PgDedup: {action} не удалась ({type(exc).__name__}: {exc})")
