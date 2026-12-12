"""Предагрегаты на чат: ``chat_counters`` вместо ``COUNT(*)`` по истории.

Зачем
-----
Списки чатов и дашборд раньше считали ``COUNT(*)`` по ``events``/``warnings``/
``punishments``/``seen_users``/``staff`` на каждый показ экрана. На партиционированной
истории это линейный скан. Поэтому числа поддерживаются инкрементально: любая
запись, меняющая счётчик, в **той же транзакции** двигает ``chat_counters``
(см. ``app/db/pg/schema.sql``), а чтение становится точечным.

Два слоя
--------
* чистые функции над словарями — ``CounterDelta``, ``apply_delta``,
  ``delta_for_event`` / ``delta_for_review_closed``. Они бэкенд-агностичны
  (никакого SQL и никакого драйвера), их проверяют юнит-тесты без PostgreSQL;
* тонкий слой хранения — ``bump`` (атомарный UPSERT) и ``read_counters*``
  (чтение готовых чисел).

Идемпотентность
---------------
``bump`` детерминирован по дельте: повторный вызов суммирует дельту ещё раз.
Защита от двойного начисления — на вызывающей стороне: ключ идемпотентности
(``event_id``, ``action_outbox.idempotency_key``, ``update_dedup``) проверяется
до записи, а ``bump`` вызывается в одной транзакции с этой записью.

Соответствие ``web/db_api.py``
------------------------------
``list_chats``/``dashboard_stats`` считают так:

* ``events_total``       — все события чата                       -> ``events_total``
* ``blocks_total``       — ``verdict = 'block'``                   -> ``blocks_total``
* ``quarantine_open``    — ``verdict = 'review'`` и ``action NOT LIKE 'manual:%'``
                                                          -> ``reviews_open``
* ``warnings_active``    — не отозванные и не истёкшие варны      -> ``warnings_active``
* ``punishments_active`` — ``kind IN ('mute', 'ban')``, активные     -> ``punishments_active``
* ``staff_count``        — строки ``staff``                       -> ``staff_count``
* ``members_seen``       — строки ``seen_users``                  -> ``members_seen``

Пример (запись события в одной транзакции с историей)::

    from app.services.counters import bump, delta_for_event

    async with pool.acquire() as conn:
        async with conn.transaction():
            event_id = await conn.fetchval("INSERT INTO events (...) VALUES (...) RETURNING id")
            await bump(conn, chat_id, delta_for_event(verdict, action), org_id=org_id)
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

#: Колонки-счётчики ``chat_counters`` в порядке схемы (все BIGINT NOT NULL).
COUNTER_FIELDS: tuple[str, ...] = (
    "events_total",
    "blocks_total",
    "reviews_open",
    "warnings_active",
    "punishments_active",
    "members_seen",
    "staff_count",
)

#: Виды наказаний, которые ``web/db_api.py`` считает «активными».
ACTIVE_PUNISHMENT_KINDS: frozenset[str] = frozenset({"mute", "ban"})

#: Префикс ``events.action`` у решений, принятых вручную модератором.
MANUAL_PREFIX = "manual:"


# --------------------------------------------------------------- delta -------


@dataclass(slots=True)
class CounterDelta:
    """Приращение счётчиков одного чата.

    Поля — те же, что колонки ``chat_counters``; ``last_event_at`` двигается
    «вверх» (``max``), а не суммой. Дельты могут быть отрицательными: закрытие
    карантина или отзыв наказания уменьшают счётчик, ``bump`` прижимает
    результат к нулю.
    """

    events_total: int = 0
    blocks_total: int = 0
    reviews_open: int = 0
    warnings_active: int = 0
    punishments_active: int = 0
    members_seen: int = 0
    staff_count: int = 0
    last_event_at: int | None = None

    def __add__(self, other: CounterDelta) -> CounterDelta:
        """Слияние дельт: счётчики суммируются, ``last_event_at`` — максимум."""
        if not isinstance(other, CounterDelta):
            return NotImplemented
        merged = CounterDelta(last_event_at=_max_ts(self.last_event_at, other.last_event_at))
        for name in COUNTER_FIELDS:
            setattr(merged, name, int(getattr(self, name)) + int(getattr(other, name)))
        return merged

    def is_zero(self) -> bool:
        """True, если кроме ``last_event_at`` двигать нечего."""
        return not any(int(getattr(self, name)) for name in COUNTER_FIELDS)

    def as_dict(self) -> dict[str, int | None]:
        """Плоское представление для логов и тестов."""
        data: dict[str, int | None] = {name: int(getattr(self, name)) for name in COUNTER_FIELDS}
        data["last_event_at"] = self.last_event_at
        return data


def _max_ts(left: int | None, right: int | None) -> int | None:
    """Максимум двух отметок времени с учётом ``None``."""
    if left is None:
        return None if right is None else int(right)
    if right is None:
        return int(left)
    return max(int(left), int(right))


def zero_counters() -> dict[str, int]:
    """Стартовый снимок счётчиков (все нули) — удобно для фейков и тестов."""
    return {name: 0 for name in COUNTER_FIELDS}


def apply_delta(
    current: Mapping[str, Any] | None,
    delta: CounterDelta,
) -> dict[str, int | None]:
    """Сложить снимок счётчиков с дельтой, не допуская отрицательных значений.

    Чистая функция: вход не мутируется. Отсутствующие ключи считаются нулём,
    ``last_event_at`` — максимум из двух (``None`` означает «событий не было»).
    """
    snapshot: dict[str, int | None] = {}
    source = current or {}
    for name in COUNTER_FIELDS:
        base = source.get(name)
        base_int = 0 if base is None else int(base)
        snapshot[name] = max(0, base_int + int(getattr(delta, name)))
    snapshot["last_event_at"] = _max_ts(
        source.get("last_event_at"),  # type: ignore[arg-type]
        delta.last_event_at,
    )
    return snapshot


# ----------------------------------------------------------- event rules -----


def action_parts(action: str | None) -> frozenset[str]:
    """Разобрать ``events.action`` в набор видов: ``'delete+ban'`` -> ``{'delete', 'ban'}``.

    Ручные решения приходят с префиксом ``manual:`` (``manual:ban``,
    ``manual:unmuteall``) — префикс снимается, чтобы правило работало одинаково.
    """
    if not action:
        return frozenset()
    raw = action.strip()
    if raw.lower().startswith(MANUAL_PREFIX):
        raw = raw[len(MANUAL_PREFIX) :]
    return frozenset(part.strip().lower() for part in raw.split("+") if part.strip())


def is_manual_action(action: str | None) -> bool:
    """True для решений модератора (``events.action`` с префиксом ``manual:``)."""
    return bool(action) and action.strip().lower().startswith(MANUAL_PREFIX)


def _action_delta(action: str | None) -> CounterDelta:
    """Часть дельты, зависящая только от действий (варн/мут/бан)."""
    parts = action_parts(action)
    delta = CounterDelta()
    if "warn" in parts:
        delta.warnings_active = 1
    if parts & ACTIVE_PUNISHMENT_KINDS:
        delta.punishments_active = 1
    return delta


def delta_for_event(verdict: str, action: str | None = None) -> CounterDelta:
    """Перевести записанное событие в приращение счётчиков чата.

    Правило (сверено с ``web/db_api.py``):

    * ``events_total`` +1 — каждое событие, независимо от вердикта;
    * ``verdict = 'block'`` -> ``blocks_total`` +1 (как ``COUNT(*) ... verdict='block'``);
    * ``verdict = 'review'`` без префикса ``manual:`` -> ``reviews_open`` +1
      (как ``quarantine_open``); закрытие карантина — ``delta_for_review_closed``;
    * действие ``warn`` -> ``warnings_active`` +1;
    * действие ``mute``/``ban`` -> ``punishments_active`` +1.

    ``members_seen``/``staff_count`` событиями не двигаются: они меняются при
    записи в ``seen_users``/``staff`` (см. докстринг модуля).
    """
    delta = _action_delta(action)
    delta.events_total = 1
    normalized = (verdict or "").strip().lower()
    if normalized == "block":
        delta.blocks_total = 1
    elif normalized == "review" and not is_manual_action(action):
        delta.reviews_open = 1
    return delta


def delta_for_review_closed(action: str | None = None) -> CounterDelta:
    """Закрыть «открытый карантин»: ``reviews_open`` -1 плюс эффект решения.

    Вызывается, когда модератор пометил review-событие (``events.action`` стал
    ``manual:*``): такой черновик уходит из очереди, а выбранное наказание
    двигает ``punishments_active``/``warnings_active``.
    """
    delta = _action_delta(action)
    delta.reviews_open = -1
    return delta


# ------------------------------------------------------------- storage ------


_BUMP_SQL = """
INSERT INTO chat_counters (
    chat_id,
    org_id,
    events_total,
    blocks_total,
    reviews_open,
    warnings_active,
    punishments_active,
    members_seen,
    staff_count,
    last_event_at,
    updated_at
) VALUES (
    $1::bigint,
    $2::bigint,
    GREATEST(0::bigint, $3::bigint),
    GREATEST(0::bigint, $4::bigint),
    GREATEST(0::bigint, $5::bigint),
    GREATEST(0::bigint, $6::bigint),
    GREATEST(0::bigint, $7::bigint),
    GREATEST(0::bigint, $8::bigint),
    GREATEST(0::bigint, $9::bigint),
    $10::bigint,
    $11::bigint
)
-- Первая вставка кламплена GREATEST'ом, а конфликтная ветка обязана складывать
-- с СЫРЫМИ параметрами: EXCLUDED здесь уже кламплен к нулю, и отрицательная
-- дельта (закрытие карантина, отзыв варна) молча терялась бы.
ON CONFLICT (chat_id) DO UPDATE SET
    org_id = COALESCE(EXCLUDED.org_id, chat_counters.org_id),
    events_total = GREATEST(0::bigint, chat_counters.events_total + $3::bigint),
    blocks_total = GREATEST(0::bigint, chat_counters.blocks_total + $4::bigint),
    reviews_open = GREATEST(0::bigint, chat_counters.reviews_open + $5::bigint),
    warnings_active = GREATEST(0::bigint, chat_counters.warnings_active + $6::bigint),
    punishments_active = GREATEST(0::bigint, chat_counters.punishments_active + $7::bigint),
    members_seen = GREATEST(0::bigint, chat_counters.members_seen + $8::bigint),
    staff_count = GREATEST(0::bigint, chat_counters.staff_count + $9::bigint),
    last_event_at = GREATEST(chat_counters.last_event_at, EXCLUDED.last_event_at),
    updated_at = EXCLUDED.updated_at
RETURNING
    chat_id,
    org_id,
    events_total,
    blocks_total,
    reviews_open,
    warnings_active,
    punishments_active,
    members_seen,
    staff_count,
    last_event_at,
    updated_at
"""

#: Готовый SELECT колонок счётчиков (переиспользуется дашбордом и списками).
COUNTER_COLUMNS = "chat_id, org_id, " + ", ".join(COUNTER_FIELDS) + ", last_event_at, updated_at"


@asynccontextmanager
async def _acquire(target: Any) -> AsyncIterator[Any]:
    """Принять пул или соединение и отдать соединение.

    ``bump`` вызывают и из пула (веб-хендлеры), и из уже открытой транзакции
    (сервис модерации) — оба варианта поддержаны без ветвления у вызывающего.
    """
    acquire = getattr(target, "acquire", None)
    if acquire is None:
        yield target
        return
    async with acquire() as conn:
        yield conn


def _row_to_dict(row: Any) -> dict[str, Any] | None:
    """Привести строку драйвера к обычному словарю с ``int``-ами."""
    if row is None:
        return None
    data = dict(row)
    for name in COUNTER_FIELDS:
        data[name] = int(data.get(name) or 0)
    data["chat_id"] = int(data["chat_id"]) if data.get("chat_id") is not None else None
    data["org_id"] = int(data["org_id"]) if data.get("org_id") is not None else None
    data["last_event_at"] = (
        int(data["last_event_at"]) if data.get("last_event_at") is not None else None
    )
    data["updated_at"] = int(data["updated_at"]) if data.get("updated_at") is not None else None
    return data


async def bump(
    target: Any,
    chat_id: int,
    delta: CounterDelta,
    *,
    org_id: int | None = None,
    now: float | int | None = None,
) -> dict[str, Any]:
    """Атомарно прибавить дельту к счётчикам чата (UPSERT одной строкой).

    Один ``INSERT ... ON CONFLICT (chat_id) DO UPDATE`` — параллельные писатели
    не теряют приращений и не блокируют друг друга дольше одной строки.
    Отрицательный результат прижимается к нулю (``GREATEST(0, ...)``), поэтому
    «двойное списание» карантина не уводит счётчик в минус.

    :param target: пул или соединение asyncpg.
    :param chat_id: чат, к которому относится дельта.
    :param delta: приращение (см. ``delta_for_event``).
    :param org_id: организация для денормализации; ``None`` не затирает прежнюю.
    :param now: момент записи (epoch-секунды), по умолчанию «сейчас».
    :return: актуальная строка ``chat_counters`` после применения дельты.
    """
    timestamp = int(now) if now is not None else int(time.time())
    params = [
        int(chat_id),
        None if org_id is None else int(org_id),
        *(int(getattr(delta, name)) for name in COUNTER_FIELDS),
        delta.last_event_at if delta.last_event_at is None else int(delta.last_event_at),
        timestamp,
    ]
    async with _acquire(target) as conn:
        row = await conn.fetchrow(_BUMP_SQL, *params)
    result = _row_to_dict(row)
    return result if result is not None else {}


async def read_counters(target: Any, chat_id: int) -> dict[str, Any] | None:
    """Прочитать счётчики одного чата (``None``, если строки ещё нет)."""
    async with _acquire(target) as conn:
        row = await conn.fetchrow(
            f"SELECT {COUNTER_COLUMNS} FROM chat_counters WHERE chat_id = $1::bigint",
            int(chat_id),
        )
    return _row_to_dict(row)


async def read_counters_bulk(
    target: Any,
    *,
    chat_ids: list[int] | tuple[int, ...] | None = None,
    org_id: int | None = None,
) -> list[dict[str, Any]]:
    """Счётчики пачки чатов (или всей организации) одним запросом.

    Замена коррелированным подзапросам ``COUNT(*)`` из ``web/db_api.list_chats``:
    один индексный скан ``chat_counters`` вместо подзапроса на каждый чат.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if org_id is not None:
        params.append(int(org_id))
        clauses.append(f"org_id = ${len(params)}::bigint")
    if chat_ids is not None:
        params.append([int(chat_id) for chat_id in chat_ids])
        clauses.append(f"chat_id = ANY(${len(params)}::bigint[])")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    async with _acquire(target) as conn:
        rows = await conn.fetch(
            f"SELECT {COUNTER_COLUMNS} FROM chat_counters{where} ORDER BY chat_id",
            *params,
        )
    return [item for item in (_row_to_dict(row) for row in rows) if item is not None]


__all__ = [
    "ACTIVE_PUNISHMENT_KINDS",
    "COUNTER_COLUMNS",
    "COUNTER_FIELDS",
    "MANUAL_PREFIX",
    "CounterDelta",
    "action_parts",
    "apply_delta",
    "bump",
    "delta_for_event",
    "delta_for_review_closed",
    "is_manual_action",
    "read_counters",
    "read_counters_bulk",
    "zero_counters",
]
