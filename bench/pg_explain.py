"""EXPLAIN-аудит горячих запросов PostgreSQL Phylax Chat Manager.

Зачем
-----
``bench/run.py`` меряет p50/p95, но не отвечает на вопрос «почему медленно».
Этот модуль показывает *план* каждого горячего запроса из ``app/db/pg/*`` и
``web/``: верхний узел, использованные индексы, признак ``Seq Scan`` по крупной
таблице, время выполнения и число строк. Годится и как разовый инструмент, и
как CI-гейт: ``--fail-on-seqscan`` возвращает код 1, если появился
последовательный скан большой таблицы (см. ``LARGE_TABLES``).

Что считается «горячим»
------------------------
Набор запросов повторяет SQL реального кода (не переписанный «для красоты»),
поэтому план соответствует тому, что увидит пользователь:

* ``list_chats``      — ``PgAnalyticsStore.list_chats`` (чаты организации + счётчики);
* ``list_events_org`` — журнал инцидентов организации за окно;
* ``list_events_chat``— журнал одного чата за окно (``idx_events_chat_created``);
* ``quarantine_page`` — очередь ручной проверки (``verdict = 'review'``);
* ``dashboard_daily`` — суточный роллап ``stats_daily`` для графика;
* ``dashboard_categories`` — топ категорий за 7 дней по ``findings``;
* ``counters_read``   — чтение предагрегатов ``chat_counters`` по организации;
* ``rules_top``       — ``GROUP BY rule_id`` (единственный агрегат по истории);
* ``users_page``      — keyset-страница участников (``seen_users``);
* ``chat_events_total`` / ``quarantine_open`` — fallback-``COUNT(*)``, который
  включается только когда счётчики не заполнены (для них Seq Scan ожидаем).

CLI::

    python -m bench.pg_explain --report md
    python -m bench.pg_explain --populate-events 20000 --report md --fail-on-seqscan
    python -m bench.pg_explain --apply-suggested-indexes --report md   # план «после»

Порог «крупной таблицы» задаётся ``--seqscan-min-rows`` (по умолчанию 1000
строк): скан таблицы на 20 строк никого не волнует, скан ``events`` — волнует.

Данные для аудита
-----------------
``prepare_dataset`` наполняет базу синтетикой (``bench.synthetic.populate_pg``),
создаёт месячные партиции под окно данных, раскладывает строки по организациям
(``org_id`` в генераторе пустой) и заполняет предагрегаты ``chat_counters`` /
``stats_daily`` — без них дашборд уходит в fallback-``COUNT(*)`` и план
получается нереалистичным.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from bench.synthetic import SyntheticConfig, populate_pg

#: Переменная окружения с DSN (как у остальных PG-инструментов проекта).
DSN_ENV: Final = "SHIELD_PG_DSN"
#: Ключ в ``settings``: параметры подготовленного набора (его переиспользуют тесты).
MARKER_KEY: Final = "bench.pg_explain.dataset"
#: Версия формата маркера (старый маркер игнорируется и набор готовится заново).
MARKER_VERSION: Final = 1
#: Размер «страницы» горячих выборок (``LIMIT``) по умолчанию.
DEFAULT_ROWS: Final = 100
#: С какого числа строк Seq Scan по крупной таблице считается проблемой.
DEFAULT_SEQSCAN_MIN_ROWS: Final = 1000
#: Окно выборки событий журнала/дашборда, сутки.
DEFAULT_WINDOW_DAYS: Final = 7
#: Длина суток в секундах (модель времени проекта — unix epoch UTC).
DAY_SECONDS: Final = 86400

_EPOCH_DATE: Final = dt.date(1970, 1, 1)

#: Таблицы, скан которых «дорогой»: истории и предагрегаты.
LARGE_TABLES: Final[tuple[str, ...]] = (
    "events",
    "events_default",
    "seen_users",
    "warnings",
    "punishments",
    "stats_daily",
    "chat_counters",
    "incident_texts",
    "reports",
    "action_outbox",
)
#: Префикс месячных партиций ``events`` (``events_2026_01``).
EVENTS_PARTITION_PREFIX: Final = "events_"

#: Индексы, которые предлагается добавить в ``db/pg/schema.sql`` (см. отчёт).
#: Здесь они создаются только на время замера — сам ``schema.sql`` не меняется.
SUGGESTED_INDEXES: Final[tuple[tuple[str, str], ...]] = (
    (
        "idx_seen_users_last_seen",
        "CREATE INDEX IF NOT EXISTS idx_seen_users_last_seen "
        "ON seen_users (last_seen DESC, chat_id DESC, user_id DESC)",
    ),
    (
        "idx_events_org_review_open",
        "CREATE INDEX IF NOT EXISTS idx_events_org_review_open "
        "ON events (org_id, created_at DESC, id DESC) "
        "WHERE verdict = 'review' AND action NOT LIKE 'manual:%'",
    ),
    (
        "idx_events_org_rule",
        "CREATE INDEX IF NOT EXISTS idx_events_org_rule "
        "ON events (org_id, rule_id) WHERE rule_id IS NOT NULL",
    ),
)

#: Таблицы, которые ``prepare_dataset`` чистит перед заливкой синтетики.
_DATA_TABLES: Final[tuple[str, ...]] = (
    "events",
    "chat_counters",
    "stats_daily",
    "incident_texts",
    "reports",
    "staff",
    "chat_rules",
    "immunities",
    "punishments",
    "warnings",
    "seen_users",
    "chats",
)

_PLACEHOLDER_RE: Final = re.compile(r"\$(\d+)")


def is_large_relation(name: str | None) -> bool:
    """Скан этой таблицы считается дорогим (``events`` и её партиции тоже)."""
    if not name:
        return False
    return name in LARGE_TABLES or name.startswith(EVENTS_PARTITION_PREFIX)


def placeholder_count(sql: str) -> int:
    """Сколько различных ``$n`` встречается в запросе (для проверок в тестах)."""
    return len({int(match) for match in _PLACEHOLDER_RE.findall(sql)})


# ---------------------------------------------------------------- модель -----


@dataclass(slots=True)
class HotQuery:
    """Горячий запрос: SQL, параметры и ожидания по плану."""

    name: str
    title: str
    sql: str
    params: list[Any] = field(default_factory=list)
    #: Индексы, на которые запрос рассчитан (для отчёта «ожидали/получили»).
    expected_indexes: tuple[str, ...] = ()
    #: ``True`` — Seq Scan здесь допустим (fallback-агрегат без индексов).
    allow_seq_scan: bool = False
    #: Пояснение к запросу (печатается в отчёте как сноска).
    note: str = ""


@dataclass(slots=True)
class SeqScan:
    """Найденный в плане последовательный скан."""

    relation: str
    node_type: str
    rows: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "relation": self.relation,
            "node_type": self.node_type,
            "rows": round(self.rows, 1),
            "large": is_large_relation(self.relation),
        }


@dataclass(slots=True)
class ExplainResult:
    """Разобранный план одного запроса."""

    name: str
    title: str
    top_node: str
    relation: str | None
    indexes: list[str]
    scanned_relations: list[str]
    seq_scans: list[SeqScan]
    planning_ms: float
    execution_ms: float
    rows: float
    allow_seq_scan: bool
    expected_indexes: tuple[str, ...]
    note: str
    sql: str = ""

    @property
    def uses_index(self) -> bool:
        """План опирается на индекс (или на партиционный pruning)."""
        return bool(self.indexes) or bool(self.partitions_scanned)

    @property
    def partitions_scanned(self) -> list[str]:
        """Партиции ``events``, которые реально читались (пусто — не читались)."""
        return [name for name in self.scanned_relations if name.startswith(EVENTS_PARTITION_PREFIX)]

    @property
    def violations(self) -> list[SeqScan]:
        """Seq Scan по крупной таблице — то, из-за чего гейт «краснеет»."""
        if self.allow_seq_scan:
            return []
        return [scan for scan in self.seq_scans if is_large_relation(scan.relation)]

    def as_dict(self) -> dict[str, Any]:
        """Сериализуемая форма для ``--report json`` и тестов."""
        return {
            "name": self.name,
            "title": self.title,
            "top_node": self.top_node,
            "relation": self.relation,
            "indexes": list(self.indexes),
            "expected_indexes": list(self.expected_indexes),
            "scanned_relations": list(self.scanned_relations),
            "partitions_scanned": self.partitions_scanned,
            "seq_scans": [scan.as_dict() for scan in self.seq_scans],
            "execution_ms": round(self.execution_ms, 3),
            "planning_ms": round(self.planning_ms, 3),
            "rows": round(self.rows, 1),
            "uses_index": self.uses_index,
            "allow_seq_scan": self.allow_seq_scan,
            "violations": [scan.as_dict() for scan in self.violations],
            "note": self.note,
        }


# -------------------------------------------------------- горячие запросы ----

# Шаблон журнала событий (как ``_EVENTS_PAGE_SQL`` в
# ``app/db/pg/analytics.py``): текст инцидента подтягивается join-ом.
_EVENT_COLUMNS = """
    e.id, e.chat_id, e.message_id, e.user_id, e.verdict, e.score,
    e.findings::text AS findings_json, e.action, e.rule_id, e.created_at,
    t.text AS incident_text
"""

_QUARANTINE_WHERE = "e.verdict = 'review' AND e.action NOT LIKE 'manual:%'"


def hot_queries(
    *,
    org_id: int,
    chat_id: int,
    now: int,
    rows: int = DEFAULT_ROWS,
    window_days: int = DEFAULT_WINDOW_DAYS,
) -> list[HotQuery]:
    """Собрать набор горячих запросов под конкретную организацию/чат.

    Параметры подставляются в SQL позиционно (``$1..$n``), поэтому значения
    зависят от данных: ``org_id``/``chat_id`` берутся из базы (см. ``pick_scope``).
    """
    since = int(now) - int(window_days) * DAY_SECONDS
    week_since = int(now) - 7 * DAY_SECONDS
    first_day = _EPOCH_DATE + dt.timedelta(days=(since // DAY_SECONDS))
    today = _EPOCH_DATE + dt.timedelta(days=(int(now) // DAY_SECONDS))

    list_chats_sql = f"""
        SELECT c.chat_id, c.title, c.enabled, c.mode, c.created_at, c.updated_at,
               c.org_id,
               COALESCE(cc.events_total, (
                   SELECT count(*) FROM events e WHERE e.chat_id = c.chat_id
               )) AS events_total,
               COALESCE(cc.blocks_total, (
                   SELECT count(*) FROM events e
                   WHERE e.chat_id = c.chat_id AND e.verdict = 'block'
               )) AS blocks_total,
               COALESCE(cc.reviews_open, (
                   SELECT count(*) FROM events e
                   WHERE e.chat_id = c.chat_id AND {_QUARANTINE_WHERE}
               )) AS quarantine_open,
               COALESCE(cc.warnings_active, (
                   SELECT count(*) FROM warnings w
                   WHERE w.chat_id = c.chat_id AND w.revoked_at IS NULL
                     AND (w.expires_at IS NULL OR w.expires_at > $2)
               )) AS warnings_active,
               COALESCE(cc.punishments_active, (
                   SELECT count(*) FROM punishments p
                   WHERE p.chat_id = c.chat_id AND p.revoked_at IS NULL
                     AND p.kind IN ('mute', 'ban')
                     AND (p.until IS NULL OR p.until > $3)
               )) AS punishments_active,
               COALESCE(cc.staff_count, (
                   SELECT count(*) FROM staff s WHERE s.chat_id = c.chat_id
               )) AS staff_count,
               COALESCE(cc.members_seen, (
                   SELECT count(*) FROM seen_users u WHERE u.chat_id = c.chat_id
               )) AS members_seen,
               cc.last_event_at
        FROM chats c
        LEFT JOIN chat_counters cc ON cc.chat_id = c.chat_id
        WHERE c.org_id = $1
        ORDER BY c.chat_id
        LIMIT $4
    """

    return [
        HotQuery(
            name="list_chats",
            title="list_chats: чаты организации + счётчики",
            sql=list_chats_sql,
            params=[org_id, int(now), int(now), int(rows)],
            expected_indexes=("idx_chats_org", "chat_counters_pkey"),
            note=(
                "COALESCE(...) ленив: подзапросы-count выполняются только для чатов "
                "без строки счётчиков"
            ),
        ),
        HotQuery(
            name="list_events_org",
            title="list_events: журнал организации за окно",
            sql=f"""
                SELECT {_EVENT_COLUMNS}
                FROM events e
                LEFT JOIN incident_texts t ON t.event_id = e.id
                WHERE e.org_id = $1 AND e.created_at >= $2
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT $3
            """,
            params=[org_id, since, int(rows)],
            expected_indexes=("idx_events_org_created",),
            note="keyset-страница (created_at, id) DESC: партиционный pruning + индекс организации",
        ),
        HotQuery(
            name="list_events_chat",
            title="list_events: журнал одного чата за окно",
            sql=f"""
                SELECT {_EVENT_COLUMNS}
                FROM events e
                LEFT JOIN incident_texts t ON t.event_id = e.id
                WHERE e.chat_id = $1 AND e.created_at >= $2
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT $3
            """,
            params=[int(chat_id), since, int(rows)],
            expected_indexes=("idx_events_chat_created",),
        ),
        HotQuery(
            name="quarantine_page",
            title="list_quarantine: очередь ручной проверки организации",
            sql=f"""
                SELECT {_EVENT_COLUMNS}
                FROM events e
                LEFT JOIN incident_texts t ON t.event_id = e.id
                WHERE e.org_id = $1 AND {_QUARANTINE_WHERE}
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT $2
            """,
            params=[org_id, int(rows)],
            expected_indexes=("idx_events_org_review_open", "idx_events_org_created"),
            note=(
                "фильтр verdict/action проверяется по строкам индекса организации; "
                "частичный индекс см. SUGGESTED_INDEXES"
            ),
        ),
        HotQuery(
            name="dashboard_daily",
            title="dashboard_stats: суточный роллап за окно",
            sql="""
                SELECT (sd.day - DATE '1970-01-01') AS day, sd.verdict, sum(sd.cnt) AS cnt
                FROM stats_daily sd
                WHERE sd.org_id = $1 AND sd.day >= $2 AND sd.day <= $3
                GROUP BY 1, 2
            """,
            params=[org_id, first_day, today],
            expected_indexes=("idx_stats_daily_org_day",),
        ),
        HotQuery(
            name="dashboard_categories",
            title="dashboard_stats: топ категорий за 7 дней",
            sql="""
                SELECT e.findings::text AS findings_json
                FROM events e
                WHERE e.org_id = $1 AND e.created_at >= $2 AND e.findings <> '[]'::jsonb
            """,
            params=[org_id, week_since],
            expected_indexes=("idx_events_org_created",),
            note="единственное место дашборда, читающее историю событий (окно 7 дней)",
        ),
        HotQuery(
            name="counters_read",
            title="счётчики: чтение chat_counters организации",
            sql="""
                SELECT chat_id, events_total, blocks_total, reviews_open, warnings_active,
                       punishments_active, members_seen, staff_count, last_event_at
                FROM chat_counters
                WHERE org_id = $1
                ORDER BY chat_id
            """,
            params=[org_id],
            expected_indexes=("idx_chat_counters_org",),
        ),
        HotQuery(
            name="rules_top",
            title="list_rules: топ сработавших правил (GROUP BY rule_id)",
            sql="""
                SELECT e.rule_id, count(*) AS hits
                FROM events e
                WHERE e.org_id = $1 AND e.rule_id IS NOT NULL
                GROUP BY e.rule_id
                ORDER BY hits DESC, e.rule_id
                LIMIT 40
            """,
            params=[org_id],
            expected_indexes=("idx_events_org_rule", "idx_events_org_created"),
            note="роллапа «правило -> счётчик» в схеме нет: агрегат по истории организации",
        ),
        HotQuery(
            name="users_page",
            title="list_users: keyset-страница участников организации",
            sql="""
                SELECT u.chat_id, u.user_id, u.username, u.full_name, u.first_seen,
                       u.last_seen, u.joined_at, s.role AS staff_role,
                       (SELECT count(*) FROM warnings w
                         WHERE w.chat_id = u.chat_id AND w.user_id = u.user_id
                           AND w.revoked_at IS NULL
                           AND (w.expires_at IS NULL OR w.expires_at > $2)) AS warnings_active,
                       (SELECT count(*) FROM punishments p
                         WHERE p.chat_id = u.chat_id AND p.user_id = u.user_id
                           AND p.revoked_at IS NULL AND p.kind IN ('mute', 'ban')
                           AND (p.until IS NULL OR p.until > $3)) AS punishments_active
                FROM seen_users u
                LEFT JOIN staff s ON s.chat_id = u.chat_id AND s.user_id = u.user_id
                WHERE u.chat_id IN (SELECT c.chat_id FROM chats c WHERE c.org_id = $1)
                ORDER BY u.last_seen DESC, u.chat_id DESC, u.user_id DESC
                LIMIT $4
            """,
            params=[org_id, int(now), int(now), int(rows)],
            expected_indexes=("idx_seen_users_last_seen",),
            note=(
                "в схеме нет индекса по last_seen: страница сортирует всю таблицу "
                "(см. SUGGESTED_INDEXES)"
            ),
        ),
        HotQuery(
            name="chat_events_total",
            title="fallback счётчика: COUNT(*) событий чата",
            sql="""
                SELECT count(*) AS events_total
                FROM events e
                WHERE e.chat_id = $1 AND e.created_at >= $2
            """,
            params=[int(chat_id), since],
            expected_indexes=("idx_events_chat_created",),
            note="включается, только когда chat_counters пуст (свежая база)",
        ),
        HotQuery(
            name="quarantine_open",
            title="fallback счётчика: размер открытого карантина",
            sql=f"""
                SELECT count(*) AS n
                FROM events e
                WHERE e.org_id = $1 AND {_QUARANTINE_WHERE}
            """,
            params=[org_id],
            allow_seq_scan=True,
            note=(
                "COUNT(*) по истории организации: без покрывающего индекса "
                "Seq Scan — нормальный план"
            ),
        ),
    ]


# ------------------------------------------------------------ разбор плана ----


def parse_explain(document: Any) -> tuple[dict[str, Any], float, float]:
    """``EXPLAIN (FORMAT JSON)`` -> ``(корневой узел, planning_ms, execution_ms)``.

    Драйвер может отдать строку, список или уже разобранный dict — приводим всё
    к одному виду, чтобы вызывающий код не зависел от драйвера.
    """
    if isinstance(document, str):
        document = json.loads(document)
    if isinstance(document, (list, tuple)):
        if not document:
            raise ValueError("пустой ответ EXPLAIN")
        document = document[0]
    root = document.get("Plan", document)
    planning = float(document.get("Planning Time") or 0.0)
    execution = float(document.get("Execution Time") or 0.0)
    return root, planning, execution


def iter_nodes(root: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Обойти дерево плана в глубину (корень первым)."""
    yield root
    for child in root.get("Plans") or ():
        yield from iter_nodes(child)


def _node_rows(node: dict[str, Any]) -> float:
    """Фактические строки узла с учётом числа циклов (для Nested Loop)."""
    actual = float(node.get("Actual Rows") or 0.0)
    loops = float(node.get("Actual Loops") or 1.0)
    return actual * loops


def collect_indexes(root: dict[str, Any]) -> list[str]:
    """Имена индексов, задействованных в плане (уникальные, по порядку обхода)."""
    names: list[str] = []
    for node in iter_nodes(root):
        index_name = node.get("Index Name")
        if index_name and index_name not in names:
            names.append(str(index_name))
    return names


def collect_relations(root: dict[str, Any]) -> list[str]:
    """Таблицы/партиции, которые читались сканами (уникальные, по порядку обхода)."""
    names: list[str] = []
    for node in iter_nodes(root):
        relation = node.get("Relation Name")
        if relation and str(relation) not in names:
            names.append(str(relation))
    return names


def find_seq_scans(document: Any, *, min_rows: int = DEFAULT_SEQSCAN_MIN_ROWS) -> list[SeqScan]:
    """Найти последовательные сканы таблиц с числом строк не меньше ``min_rows``.

    ``min_rows`` отсекает мелочь: скан справочника на десять строк — не проблема.
    Параметр ``pages_per_range``-скан BRIN сюда не попадает (это другой узел).
    """
    root, _planning, _execution = parse_explain(document)
    scans: list[SeqScan] = []
    for node in iter_nodes(root):
        node_type = str(node.get("Node Type") or "")
        if "Seq Scan" not in node_type:
            continue
        rows = _node_rows(node)
        if rows < min_rows:
            continue
        scans.append(
            SeqScan(
                relation=str(node.get("Relation Name") or "?"),
                node_type=node_type,
                rows=rows,
            )
        )
    return scans


# ------------------------------------------------------------- исполнение ----


def _first_index_hint(root: dict[str, Any]) -> str:
    """Человекочитаемая подсказка о верхнем узле плана."""
    node_type = str(root.get("Node Type") or "?")
    relation = root.get("Relation Name")
    return f"{node_type} on {relation}" if relation else node_type


async def explain_query(
    conn: Any,
    query: HotQuery,
    *,
    min_rows: int = DEFAULT_SEQSCAN_MIN_ROWS,
) -> ExplainResult:
    """Выполнить ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`` одного запроса.

    ``ANALYZE`` реально исполняет запрос — набор запросов только читающий
    (``SELECT``), поэтому это безопасно.
    """
    document = await fetch_explain(conn, query.sql, *query.params)
    root, planning, execution = parse_explain(document)
    return ExplainResult(
        name=query.name,
        title=query.title,
        top_node=_first_index_hint(root),
        relation=(str(root["Relation Name"]) if root.get("Relation Name") else None),
        indexes=collect_indexes(root),
        scanned_relations=collect_relations(root),
        seq_scans=find_seq_scans(document, min_rows=min_rows),
        planning_ms=planning,
        execution_ms=execution,
        rows=_node_rows(root),
        allow_seq_scan=query.allow_seq_scan,
        expected_indexes=query.expected_indexes,
        note=query.note,
        sql=query.sql.strip(),
    )


async def fetch_explain(conn: Any, sql: str, *params: Any) -> Any:
    """Отправить ``EXPLAIN`` в базу и вернуть сырой JSON-документ плана."""
    row = await conn.fetchrow(
        f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}",
        *params,
    )
    if row is None:
        raise RuntimeError("EXPLAIN не вернул ни одной строки")
    return row[0]


async def run_audit(
    conn: Any,
    *,
    org_id: int,
    chat_id: int,
    now: int | None = None,
    rows: int = DEFAULT_ROWS,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_rows: int = DEFAULT_SEQSCAN_MIN_ROWS,
) -> list[ExplainResult]:
    """Прогнать весь набор горячих запросов и вернуть разобранные планы."""
    moment = int(now) if now is not None else int(time.time())
    queries = hot_queries(
        org_id=org_id,
        chat_id=chat_id,
        now=moment,
        rows=rows,
        window_days=window_days,
    )
    results: list[ExplainResult] = []
    for query in queries:
        results.append(await explain_query(conn, query, min_rows=min_rows))
    return results


def violations(results: Sequence[ExplainResult]) -> list[ExplainResult]:
    """Запросы, в плане которых есть Seq Scan по крупной таблице."""
    return [result for result in results if result.violations]


# ------------------------------------------------------- подготовка данных ----


async def _ensure_schema(conn: Any) -> None:
    """Довести базу до версии, которую ждёт роллап (baseline + миграции).

    Аудит может прийти на базу, созданную до ``004``: там ещё старый ключ
    ``stats_daily``, и upsert в ``refresh_stats_daily`` упадёт. Подготовка
    явно прогоняет мигратор; на уже мигрированной базе это no-op.
    """
    from app.db.pg.migrate import MIGRATIONS_DIR, apply_schema
    from app.db.schema.versions import apply_registry, load_migrations

    await apply_schema(conn)
    await apply_registry(conn, load_migrations(MIGRATIONS_DIR))


def month_bounds(year: int, month: int) -> tuple[int, int]:
    """Unix-границы месяца UTC: ``(начало месяца, начало следующего)``."""
    start = dt.datetime(year, month, 1, tzinfo=dt.timezone.utc)
    end = dt.datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=dt.timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


async def ensure_partitions(conn: Any, *, since: float, until: float) -> list[str]:
    """Создать месячные партиции ``events``, покрывающие ``[since, until]``.

    ``db/pg/schema.sql`` держит только ``events_default``; партиции создаёт
    ``app/db/pg/migrate.py`` (A1). Здесь они нужны, чтобы синтетика за окно
    ``days`` попала в месячные партиции, а не в DEFAULT: иначе партиционный
    pruning проверить нельзя. DDL идемпотентен (``IF NOT EXISTS``).
    """
    start = dt.datetime.fromtimestamp(float(since), tz=dt.timezone.utc)
    end = dt.datetime.fromtimestamp(float(until), tz=dt.timezone.utc)
    names: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        low, high = month_bounds(year, month)
        name = f"{EVENTS_PARTITION_PREFIX}{year:04d}_{month:02d}"
        await conn.execute(
            f"CREATE TABLE IF NOT EXISTS {name} "
            f"PARTITION OF events FOR VALUES FROM ({low}) TO ({high})"
        )
        names.append(name)
        year, month = (year + (month == 12), month % 12 + 1)
    return names


async def truncate_tables(conn: Any) -> None:
    """Очистить таблицы, которые наполняет ``prepare_dataset``."""
    await conn.execute(f"TRUNCATE {', '.join(_DATA_TABLES)} RESTART IDENTITY CASCADE")


async def assign_organizations(conn: Any, *, orgs: int = 4, first_org: int = 1) -> int:
    """Разложить данные по ``orgs`` организациям (генератор оставляет ``org_id`` пустым).

    Арендатор берётся детерминированно из ``chat_id``, поэтому повторный прогон
    даёт то же распределение, а события/варны/наказания получают тот же
    ``org_id``, что и их чат (как в боевой записи).
    """
    if orgs < 1:
        raise ValueError("orgs должен быть >= 1")
    await conn.execute(
        "UPDATE chats SET org_id = $1 + (abs(chat_id) % $2)",
        int(first_org),
        int(orgs),
    )
    for table in ("events", "warnings", "punishments"):
        await conn.execute(
            f"UPDATE {table} t SET org_id = c.org_id FROM chats c WHERE c.chat_id = t.chat_id"
        )
    rows = await conn.fetchval("SELECT count(*) FROM chats WHERE org_id IS NOT NULL")
    return int(rows or 0)


async def refresh_counters(conn: Any, *, now: int | None = None) -> int:
    """Пересчитать ``chat_counters`` из базовых таблиц (как ``app/services/counters.py``).

    Дашборд читает именно эти числа; с пустой таблицей счётчиков все запросы
    уходят в fallback-``COUNT(*)`` и план получается нереалистичным.
    """
    moment = int(now) if now is not None else int(time.time())
    rows = await conn.fetch(
        """
        INSERT INTO chat_counters (chat_id, org_id, events_total, blocks_total, reviews_open,
                                   warnings_active, punishments_active, members_seen,
                                   staff_count, last_event_at, updated_at)
        SELECT c.chat_id, c.org_id,
               (SELECT count(*) FROM events e WHERE e.chat_id = c.chat_id),
               (SELECT count(*) FROM events e
                 WHERE e.chat_id = c.chat_id AND e.verdict = 'block'),
               (SELECT count(*) FROM events e
                 WHERE e.chat_id = c.chat_id AND e.verdict = 'review'
                   AND e.action NOT LIKE 'manual:%'),
               (SELECT count(*) FROM warnings w
                 WHERE w.chat_id = c.chat_id AND w.revoked_at IS NULL
                   AND (w.expires_at IS NULL OR w.expires_at > $1)),
               (SELECT count(*) FROM punishments p
                 WHERE p.chat_id = c.chat_id AND p.revoked_at IS NULL
                   AND p.kind IN ('mute', 'ban')
                   AND (p.until IS NULL OR p.until > $1)),
               (SELECT count(*) FROM seen_users u WHERE u.chat_id = c.chat_id),
               (SELECT count(*) FROM staff s WHERE s.chat_id = c.chat_id),
               (SELECT max(e.created_at) FROM events e WHERE e.chat_id = c.chat_id),
               $1
        FROM chats c
        ON CONFLICT (chat_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            events_total = EXCLUDED.events_total,
            blocks_total = EXCLUDED.blocks_total,
            reviews_open = EXCLUDED.reviews_open,
            warnings_active = EXCLUDED.warnings_active,
            punishments_active = EXCLUDED.punishments_active,
            members_seen = EXCLUDED.members_seen,
            staff_count = EXCLUDED.staff_count,
            last_event_at = EXCLUDED.last_event_at,
            updated_at = EXCLUDED.updated_at
        RETURNING 1
        """,
        moment,
    )
    return len(rows)


async def refresh_stats_daily(conn: Any) -> int:
    """Пересчитать ``stats_daily`` из ``events`` одним проходом (аналог ``rollup_day``)."""
    rows = await conn.fetch(
        """
        INSERT INTO stats_daily (chat_id, org_id, day, verdict, cnt)
        SELECT e.chat_id, e.org_id,
               DATE '1970-01-01' + ((e.created_at / 86400)::int),
               e.verdict,
               count(*)::bigint
        FROM events e
        GROUP BY e.chat_id, e.org_id, (e.created_at / 86400)::int, e.verdict
        ON CONFLICT ON CONSTRAINT stats_daily_chat_org_day_verdict_key DO UPDATE SET
            cnt = EXCLUDED.cnt
        RETURNING 1
        """
    )
    return len(rows)


async def apply_suggested_indexes(conn: Any) -> list[str]:
    """Создать индексы из ``SUGGESTED_INDEXES`` (только для замера «после»)."""
    names: list[str] = []
    for name, ddl in SUGGESTED_INDEXES:
        await conn.execute(ddl)
        names.append(name)
    return names


async def drop_suggested_indexes(conn: Any) -> list[str]:
    """Удалить индексы из ``SUGGESTED_INDEXES`` (вернуть базу к состоянию схемы)."""
    names: list[str] = []
    for name, _ddl in SUGGESTED_INDEXES:
        await conn.execute(f"DROP INDEX IF EXISTS {name}")
        names.append(name)
    return names


async def pick_scope(conn: Any) -> tuple[int, int]:
    """Выбрать «самую населённую» организацию и один её чат для аудита."""
    row = await conn.fetchrow(
        "SELECT org_id, count(*) AS chats FROM chats "
        "WHERE org_id IS NOT NULL GROUP BY org_id ORDER BY chats DESC, org_id LIMIT 1"
    )
    if row is None:
        raise RuntimeError("в базе нет чатов с org_id — сначала prepare_dataset()")
    org_id = int(row["org_id"])
    chat_id = await conn.fetchval(
        "SELECT chat_id FROM chats WHERE org_id = $1 ORDER BY chat_id LIMIT 1", org_id
    )
    if chat_id is None:
        raise RuntimeError(f"у организации {org_id} нет чатов")
    return org_id, int(chat_id)


async def read_marker(conn: Any) -> dict[str, Any] | None:
    """Прочитать маркер подготовленного набора из ``settings`` (или ``None``)."""
    raw = await conn.fetchval("SELECT value FROM settings WHERE key = $1", MARKER_KEY)
    if not raw:
        return None
    try:
        marker = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(marker, dict) or marker.get("version") != MARKER_VERSION:
        return None
    return marker


async def write_marker(conn: Any, marker: dict[str, Any]) -> None:
    """Сохранить параметры набора, чтобы повторный прогон не переливал данные."""
    payload = json.dumps(marker, ensure_ascii=False, sort_keys=True)
    await conn.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES ($1, $2, $3) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
        "updated_at = EXCLUDED.updated_at",
        MARKER_KEY,
        payload,
        int(marker.get("now") or time.time()),
    )


async def prepare_dataset(
    conn: Any,
    *,
    chats: int = 60,
    events_per_chat: int = 350,
    users_per_chat: int = 20,
    days: int = 60,
    orgs: int = 4,
    seed: int = 42,
    now: int | None = None,
    truncate: bool = True,
) -> dict[str, Any]:
    """Наполнить базу синтетикой, готовой к EXPLAIN-аудиту.

    Шаги: очистка -> партиции под окно данных -> ``populate_pg`` -> раскладка по
    организациям -> предагрегаты (``chat_counters``, ``stats_daily``).
    Возвращает сводку (полезно и в тестах, и в отчёте).
    """
    moment = int(now) if now is not None else int(time.time())
    await _ensure_schema(conn)
    if truncate:
        await truncate_tables(conn)
    window_start = moment - int(days) * DAY_SECONDS
    partitions = await ensure_partitions(
        conn, since=window_start - DAY_SECONDS, until=moment + DAY_SECONDS
    )
    cfg = SyntheticConfig(
        chats=int(chats),
        events_per_chat=int(events_per_chat),
        users_per_chat=int(users_per_chat),
        seed=int(seed),
        days=int(days),
        now=moment,
    )
    populated = await populate_pg(conn, cfg, batch=1000)
    chats_with_org = await assign_organizations(conn, orgs=orgs)
    counters = await refresh_counters(conn, now=moment)
    stats_rows = await refresh_stats_daily(conn)
    # Собираем статистику только по таблицам аудита: ``ANALYZE`` всей базы на
    # медленном диске занимает минуты и тесту это ни к чему.
    await conn.execute(
        "ANALYZE chats, events, chat_counters, stats_daily, seen_users, "
        "warnings, punishments, staff, incident_texts"
    )
    info = {
        "now": moment,
        "partitions": partitions,
        "populated": populated.as_dict(),
        "chats_with_org": chats_with_org,
        "chats_org": orgs,
        "counters_rows": counters,
        "stats_daily_rows": stats_rows,
    }
    marker = {
        "version": MARKER_VERSION,
        "now": moment,
        "chats": int(chats),
        "events_per_chat": int(events_per_chat),
        "users_per_chat": int(users_per_chat),
        "days": int(days),
        "orgs": int(orgs),
        "seed": int(seed),
        "events": int(info["populated"]["inserted"].get("events", 0)),
    }
    await write_marker(conn, marker)
    info["marker"] = marker
    return info


# --------------------------------------------------------------- отчёты -----

_MD_HEADER: Final = (
    "| Запрос | Верхний узел | Индексы | Партиций events | Строк | Время, мс | Seq Scan |\n"
    "|---|---|---|---:|---:|---:|---|\n"
)


def _fmt_indexes(result: ExplainResult) -> str:
    """Индексы для ячейки таблицы (или «—»)."""
    return ", ".join(result.indexes) if result.indexes else "—"


def _fmt_seq_scans(result: ExplainResult) -> str:
    """Краткая сводка Seq Scan: только крупные таблицы важны."""
    if not result.seq_scans:
        return "—"
    parts = [f"{scan.relation} ({int(scan.rows)} стр.)" for scan in result.seq_scans]
    mark = "⚠" if result.violations else "ok"
    return f"{mark} " + ", ".join(parts)


def render_markdown(
    results: Sequence[ExplainResult],
    *,
    meta: dict[str, Any] | None = None,
) -> str:
    """Markdown-отчёт: строка на запрос + сноски по проблемным местам."""
    lines: list[str] = ["# EXPLAIN-аудит горячих запросов (PostgreSQL)", ""]
    if meta:
        parts = [f"{key}: `{value}`" for key, value in meta.items()]
        lines.append("- " + "; ".join(parts))
        lines.append("")
    lines.append(_MD_HEADER.rstrip("\n"))
    for result in results:
        lines.append(
            f"| `{result.name}` | {result.top_node} | {_fmt_indexes(result)} | "
            f"{len(result.partitions_scanned)} | {int(result.rows)} | "
            f"{result.execution_ms:.2f} | {_fmt_seq_scans(result)} |"
        )
    bad = violations(results)
    lines.append("")
    if bad:
        lines.append("## Seq Scan по крупным таблицам")
        lines.append("")
        for result in bad:
            for scan in result.violations:
                lines.append(
                    f"- `{result.name}`: {scan.node_type} по `{scan.relation}` "
                    f"({int(scan.rows)} стр.)"
                )
    else:
        lines.append("Seq Scan по крупным таблицам не найден.")
    notes = [result for result in results if result.note]
    if notes:
        lines.append("")
        lines.append("## Сноски")
        lines.append("")
        for result in notes:
            lines.append(f"- `{result.name}` — {result.note}")
    return "\n".join(lines) + "\n"


def render_console(results: Sequence[ExplainResult]) -> str:
    """Компактная консольная таблица (по умолчанию)."""
    header = f"{'запрос':24} {'план':34} {'индексы':40} {'мс':>8} {'строк':>7} seq"
    lines = [header, "-" * len(header)]
    for result in results:
        lines.append(
            f"{result.name:24} {result.top_node[:34]:34} {_fmt_indexes(result)[:40]:40} "
            f"{result.execution_ms:8.2f} {int(result.rows):7d} "
            f"{'!' if result.violations else ''}"
        )
    return "\n".join(lines)


def to_json_document(
    results: Sequence[ExplainResult],
    *,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Полный JSON-отчёт: метаданные, запросы, найденные Seq Scan."""
    bad = violations(results)
    return {
        "meta": dict(meta or {}),
        "queries": [result.as_dict() for result in results],
        "seq_scans": [
            {"query": result.name, **scan.as_dict()}
            for result in results
            for scan in result.seq_scans
        ],
        "violations": [
            {"query": result.name, **scan.as_dict()} for result in bad for scan in result.violations
        ],
        "summary": {
            "queries": len(results),
            "with_index": sum(1 for result in results if result.uses_index),
            "seq_scan_violations": sum(len(result.violations) for result in bad),
            "total_execution_ms": round(sum(result.execution_ms for result in results), 3),
        },
    }


def suggested_index_sql() -> str:
    """Готовые ``CREATE INDEX`` для оркестратора (в виде SQL-сниппета)."""
    return ";\n".join(ddl for _name, ddl in SUGGESTED_INDEXES) + ";\n"


# ----------------------------------------------------------------- CLI -----


def build_parser() -> argparse.ArgumentParser:
    """Разобрать аргументы командной строки утилиты."""
    parser = argparse.ArgumentParser(
        prog="python -m bench.pg_explain",
        description="EXPLAIN-аудит горячих запросов PostgreSQL Phylax Chat Manager",
    )
    parser.add_argument("--dsn", default=os.environ.get(DSN_ENV, ""), help="DSN PostgreSQL")
    parser.add_argument(
        "--rows",
        type=int,
        default=DEFAULT_ROWS,
        help="размер страницы горячих выборок (LIMIT), по умолчанию 100",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help="окно выборки событий в сутках, по умолчанию 7",
    )
    parser.add_argument(
        "--report",
        choices=("console", "json", "md"),
        default="console",
        help="формат отчёта: console (таблица), json, md",
    )
    parser.add_argument(
        "--fail-on-seqscan",
        action="store_true",
        help="код возврата 1, если найден Seq Scan по крупной таблице",
    )
    parser.add_argument(
        "--seqscan-min-rows",
        type=int,
        default=DEFAULT_SEQSCAN_MIN_ROWS,
        help="с какого числа строк Seq Scan считается проблемой (по умолчанию 1000)",
    )
    parser.add_argument("--org-id", type=int, default=None, help="организация для аудита")
    parser.add_argument("--chat-id", type=int, default=None, help="чат для аудита")
    parser.add_argument(
        "--populate-events",
        type=int,
        default=0,
        help="наполнить базу синтетикой на N событий перед анализом (0 — не наполнять)",
    )
    parser.add_argument(
        "--populate-chats",
        type=int,
        default=0,
        help="сколько чатов создать при --populate-events (по умолчанию N / 350)",
    )
    parser.add_argument(
        "--populate-users-per-chat",
        type=int,
        default=20,
        help="участников на чат при --populate-events",
    )
    parser.add_argument(
        "--populate-days",
        type=int,
        default=60,
        help="глубина истории при --populate-events (сутки)",
    )
    parser.add_argument(
        "--orgs",
        type=int,
        default=4,
        help="на сколько организаций разложить синтетику",
    )
    parser.add_argument(
        "--now",
        type=int,
        default=None,
        help="«сейчас» для окон запросов (unix-секунды); по умолчанию время системы",
    )
    parser.add_argument(
        "--apply-suggested-indexes",
        action="store_true",
        help="создать индексы из SUGGESTED_INDEXES перед замером (план «после»)",
    )
    parser.add_argument(
        "--drop-suggested-indexes",
        action="store_true",
        help="удалить индексы из SUGGESTED_INDEXES (вернуть состояние схемы)",
    )
    parser.add_argument(
        "--print-indexes",
        action="store_true",
        help="напечатать готовый SQL предложенных индексов и выйти",
    )
    return parser


async def _connect(dsn: str) -> Any:
    """Открыть одно соединение asyncpg (драйвер берём лениво)."""
    import asyncpg

    return await asyncpg.connect(dsn)


async def run_cli(args: argparse.Namespace) -> int:
    """Тело CLI: подготовка -> аудит -> отчёт -> код возврата."""
    if args.print_indexes:
        print(suggested_index_sql())
        return 0
    dsn = (args.dsn or "").strip()
    if not dsn:
        raise SystemExit(f"не задан DSN: передайте --dsn или {DSN_ENV}")

    conn = await _connect(dsn)
    try:
        prepared: dict[str, Any] | None = None
        if args.populate_events > 0:
            chats = args.populate_chats or max(1, args.populate_events // 350)
            events_per_chat = max(1, args.populate_events // chats)
            prepared = await prepare_dataset(
                conn,
                chats=chats,
                events_per_chat=events_per_chat,
                users_per_chat=args.populate_users_per_chat,
                days=args.populate_days,
                orgs=args.orgs,
                now=args.now,
            )
        if args.drop_suggested_indexes:
            await drop_suggested_indexes(conn)
        if args.apply_suggested_indexes:
            await apply_suggested_indexes(conn)

        org_id, chat_id = await pick_scope(conn)
        if args.org_id is not None:
            org_id = args.org_id
        if args.chat_id is not None:
            chat_id = args.chat_id

        moment = args.now
        if moment is None and prepared is not None:
            moment = prepared["now"]
        if moment is None:
            marker = await read_marker(conn)
            moment = marker.get("now") if marker else None

        results = await run_audit(
            conn,
            org_id=org_id,
            chat_id=chat_id,
            now=moment,
            rows=args.rows,
            window_days=args.window_days,
            min_rows=args.seqscan_min_rows,
        )
        meta = {
            "dsn": dsn,
            "org_id": org_id,
            "chat_id": chat_id,
            "rows": args.rows,
            "window_days": args.window_days,
            "seqscan_min_rows": args.seqscan_min_rows,
            "suggested_indexes": args.apply_suggested_indexes,
        }
        if prepared is not None:
            meta["events"] = prepared["populated"]["inserted"].get("events", 0)
        if args.report == "json":
            print(json.dumps(to_json_document(results, meta=meta), ensure_ascii=False, indent=2))
        elif args.report == "md":
            print(render_markdown(results, meta=meta))
        else:
            print(render_console(results))

        bad = violations(results)
        if args.fail_on_seqscan and bad:
            print(
                f"\nSeq Scan по крупным таблицам: {len(bad)} запрос(ов) — "
                + ", ".join(result.name for result in bad),
            )
            return 1
        return 0
    finally:
        await conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа: разобрать аргументы и выполнить аудит."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return asyncio.run(run_cli(args))


if __name__ == "__main__":  # pragma: no cover - запуск руками
    raise SystemExit(main())
