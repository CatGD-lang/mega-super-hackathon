"""Тесты EXPLAIN-аудита горячих запросов PostgreSQL (``bench/pg_explain.py``).

Часть тестов не требует базы (разбор плана, рендеринг отчёта, каталог
запросов), остальные идут на живом PG из ``SHIELD_PG_DSN`` и скипаются, если
DSN не задан. Данные для аудита готовятся один раз на процесс
(``prepare_dataset``) — тест должен укладываться в минуту даже на медленном
диске, поэтому профиль маленький: 12 чатов × 120 событий.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import pytest_asyncio

from bench.pg_explain import (
    DEFAULT_SEQSCAN_MIN_ROWS,
    ExplainResult,
    SeqScan,
    apply_suggested_indexes,
    build_parser,
    find_seq_scans,
    hot_queries,
    is_large_relation,
    parse_explain,
    placeholder_count,
    prepare_dataset,
    read_marker,
    render_console,
    render_markdown,
    run_audit,
    run_cli,
    to_json_document,
    violations,
)
from tests.pg_support import PG_DSN, available

needs_pg = pytest.mark.skipif(not available(), reason="SHIELD_PG_DSN не задан")

#: «Сейчас» для аудита: фиксированное, чтобы окна запросов были воспроизводимы.
FIXED_NOW = 1_780_000_000

#: Ожидаемые имена горячих запросов (набор не должен «поплыть» незаметно).
EXPECTED_QUERIES = {
    "list_chats",
    "list_events_org",
    "list_events_chat",
    "quarantine_page",
    "dashboard_daily",
    "dashboard_categories",
    "counters_read",
    "rules_top",
    "users_page",
    "chat_events_total",
    "quarantine_open",
}

#: Параметры тестового профиля: маленький, но с реальными партициями и роллапом.
DATASET_CONFIG: dict[str, Any] = {
    "chats": 12,
    "events_per_chat": 120,
    "users_per_chat": 4,
    "days": 40,
    "orgs": 2,
    "seed": 7,
}

#: Данные, подготовленные один раз на процесс (переиспользуются всеми тестами).
_DATASET: dict[str, Any] = {}


@pytest_asyncio.fixture
async def conn() -> Any:
    """Одно соединение asyncpg на тест (без пула: тестам хватает)."""
    asyncpg = pytest.importorskip("asyncpg")
    connection = await asyncpg.connect(PG_DSN)
    try:
        yield connection
    finally:
        await connection.close()


async def _dataset_ready(conn: Any, marker: dict[str, Any]) -> bool:
    """Совпадает ли число событий в базе с тем, что записано в маркере."""
    events = await conn.fetchval("SELECT count(*) FROM events")
    return int(events or 0) >= int(marker.get("events") or 0) > 0


@pytest_asyncio.fixture
async def dataset(conn: Any) -> dict[str, Any]:
    """Подготовить БД один раз: синтетика, предагрегаты и предложенные индексы.

    Наполнение на медленном диске занимает секунды, поэтому набор переиспользуется
    и внутри процесса (``_DATASET``), и между прогонами (маркер в ``settings``,
    его пишет ``prepare_dataset``): тест не должен каждый раз переливать базу.
    """
    if not _DATASET:
        marker = await read_marker(conn)
        if marker is not None and await _dataset_ready(conn, marker):
            info: dict[str, Any] = {
                "now": int(marker["now"]),
                "partitions": list(marker.get("partitions") or []),
                "marker": marker,
                "populated": {"inserted": {"events": int(marker.get("events") or 0)}},
            }
        else:
            info = await prepare_dataset(conn, **DATASET_CONFIG)
        await apply_suggested_indexes(conn)
        info["org_id"], info["chat_id"] = await _pick_scope(conn)
        _DATASET.update(info)
    return _DATASET


async def _pick_scope(conn: Any) -> tuple[int, int]:
    """Самая населённая организация и её первый чат."""
    org_id = await conn.fetchval(
        "SELECT org_id FROM chats WHERE org_id IS NOT NULL "
        "GROUP BY org_id ORDER BY count(*) DESC, org_id LIMIT 1"
    )
    chat_id = await conn.fetchval(
        "SELECT chat_id FROM chats WHERE org_id = $1 ORDER BY chat_id LIMIT 1", org_id
    )
    return int(org_id), int(chat_id)


# ------------------------------------------------------- без базы ----------


def test_catalog_names_and_placeholders() -> None:
    """Каталог запросов полон, имена уникальны, ``$n`` совпадают с параметрами."""
    queries = hot_queries(org_id=1, chat_id=2, now=FIXED_NOW, rows=50)

    names = [query.name for query in queries]
    assert set(names) == EXPECTED_QUERIES
    assert len(names) == len(set(names)), "имена запросов должны быть уникальны"

    for query in queries:
        assert query.title, f"{query.name}: пустой заголовок"
        assert query.sql.strip(), f"{query.name}: пустой SQL"
        assert placeholder_count(query.sql) == len(query.params), (
            f"{query.name}: число $n не совпадает с числом параметров"
        )


def test_large_relation_detection() -> None:
    """Партиции ``events`` считаются той же крупной таблицей, что и родитель."""
    assert is_large_relation("events")
    assert is_large_relation("events_2026_01")
    assert is_large_relation("seen_users")
    assert not is_large_relation("chats")
    assert not is_large_relation(None)


def test_parse_explain_accepts_driver_shapes() -> None:
    """Разбор плана не зависит от того, что вернул драйвер: строка/список/dict."""
    document = {
        "Plan": {"Node Type": "Index Scan", "Index Name": "idx_events_org_created"},
        "Planning Time": 0.5,
        "Execution Time": 1.25,
    }
    root_from_dict, planning, execution = parse_explain(document)
    root_from_str, _, _ = parse_explain(json.dumps(document))
    root_from_list, _, _ = parse_explain([document])

    assert root_from_dict["Node Type"] == "Index Scan"
    assert root_from_str == root_from_dict
    assert root_from_list == root_from_dict
    assert planning == pytest.approx(0.5)
    assert execution == pytest.approx(1.25)


def test_find_seq_scans_threshold_and_large_flag() -> None:
    """Порог строк отсекает мелочь, а признак «крупной таблицы» виден в отчёте."""
    document = {
        "Plan": {
            "Node Type": "Seq Scan",
            "Relation Name": "events_2026_01",
            "Actual Rows": 5000,
            "Actual Loops": 1,
            "Plans": [
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "chats",
                    "Actual Rows": 3,
                    "Actual Loops": 1,
                }
            ],
        }
    }

    high = find_seq_scans(document, min_rows=1000)
    assert [scan.relation for scan in high] == ["events_2026_01"]
    assert high[0].as_dict()["large"] is True
    assert find_seq_scans(document, min_rows=1)[1].relation == "chats"
    assert find_seq_scans(document, min_rows=10_000) == []


def _sample_result(**overrides: Any) -> ExplainResult:
    """Собрать результат плана для проверок рендеринга (без базы)."""
    fields: dict[str, Any] = {
        "name": "list_events_org",
        "title": "list_events: журнал организации за окно",
        "top_node": "Limit",
        "relation": None,
        "indexes": ["idx_events_org_created"],
        "scanned_relations": ["events_2026_01"],
        "seq_scans": [],
        "planning_ms": 0.2,
        "execution_ms": 1.5,
        "rows": 100.0,
        "allow_seq_scan": False,
        "expected_indexes": ("idx_events_org_created",),
        "note": "keyset-страница",
        "sql": "SELECT 1",
    }
    fields.update(overrides)
    return ExplainResult(**fields)


def test_render_markdown_has_required_fields() -> None:
    """Markdown-отчёт содержит колонки плана/индексов/времени и раздел Seq Scan."""
    results = [
        _sample_result(),
        _sample_result(
            name="users_page",
            top_node="Seq Scan on seen_users",
            indexes=[],
            scanned_relations=["seen_users"],
            seq_scans=[SeqScan(relation="seen_users", node_type="Seq Scan", rows=1200)],
        ),
    ]

    report = render_markdown(results, meta={"dsn": "postgresql://...", "rows": 100})

    for column in ("Запрос", "Верхний узел", "Индексы", "Время, мс", "Seq Scan"):
        assert column in report
    assert "`list_events_org`" in report
    assert "idx_events_org_created" in report
    assert "Seq Scan по крупным таблицам" in report
    assert "`users_page`: Seq Scan по `seen_users`" in report
    assert "Seq Scan по крупным таблицам не найден" in render_markdown([_sample_result()])


def test_json_document_shape() -> None:
    """JSON-отчёт: метаданные, запросы, найденные Seq Scan и сводка."""
    bad = _sample_result(
        name="users_page",
        seq_scans=[SeqScan(relation="seen_users", node_type="Seq Scan", rows=5000)],
    )
    document = to_json_document([_sample_result(), bad], meta={"org_id": 7})

    assert document["meta"]["org_id"] == 7
    assert len(document["queries"]) == 2
    assert document["summary"]["queries"] == 2
    assert document["summary"]["seq_scan_violations"] == 1
    assert document["violations"][0]["query"] == "users_page"
    assert document["violations"][0]["relation"] == "seen_users"
    assert "execution_ms" in document["queries"][0]
    json.dumps(document)  # сериализуемо без кастомных энкодеров


def test_console_render_is_single_line_per_query() -> None:
    """Консольный отчёт — шапка + строка на запрос (его читают глазами)."""
    text = render_console([_sample_result(), _sample_result(name="counters_read")])
    lines = text.strip().splitlines()
    assert len(lines) == 4  # шапка, разделитель, две строки
    assert "list_events_org" in lines[2]
    assert "counters_read" in lines[3]


def test_violations_skips_expected_seq_scans() -> None:
    """Fallback-агрегат с ``allow_seq_scan`` не считается нарушением."""
    scan = SeqScan(relation="events", node_type="Seq Scan", rows=99_999)
    expected = _sample_result(name="quarantine_open", allow_seq_scan=True, seq_scans=[scan])
    unexpected = _sample_result(name="list_chats", seq_scans=[scan])

    assert violations([expected]) == []
    assert violations([expected, unexpected]) == [unexpected]


# -------------------------------------------------------- на живом PG ------


@needs_pg
async def test_prepared_dataset_is_partitioned(conn: Any, dataset: dict[str, Any]) -> None:
    """Синтетика легла в месячные партиции, а не в ``events_default``."""
    partitions = await conn.fetch(
        "SELECT c.relname AS name FROM pg_inherits i "
        "JOIN pg_class c ON c.oid = i.inhrelid "
        "JOIN pg_class p ON p.oid = i.inhparent "
        "WHERE p.relname = 'events' AND c.relname <> 'events_default' ORDER BY 1"
    )
    assert partitions, "должны существовать месячные партиции"
    default_rows = await conn.fetchval("SELECT count(*) FROM events_default")
    assert default_rows == 0, "все события должны попасть в месячные партиции"
    assert await conn.fetchval("SELECT count(*) FROM chat_counters") > 0
    assert await conn.fetchval("SELECT count(*) FROM stats_daily") > 0


@needs_pg
async def test_audit_returns_full_reports(conn: Any, dataset: dict[str, Any]) -> None:
    """Аудит отдаёт по отчёту на каждый запрос, и в отчёте есть все поля."""
    results = await run_audit(
        conn,
        org_id=dataset["org_id"],
        chat_id=dataset["chat_id"],
        now=dataset["now"],
        rows=50,
        min_rows=DEFAULT_SEQSCAN_MIN_ROWS,
    )

    assert {result.name for result in results} == EXPECTED_QUERIES
    for result in results:
        payload = result.as_dict()
        assert payload["top_node"]
        assert payload["execution_ms"] >= 0.0
        assert payload["rows"] >= 0.0
        for key in ("indexes", "partitions_scanned", "seq_scans", "violations", "note"):
            assert key in payload


@needs_pg
async def test_key_queries_use_index_or_pruning(conn: Any, dataset: dict[str, Any]) -> None:
    """Ключевые выборки идут с партиционным pruning и без сканов большой таблицы."""
    results = {
        result.name: result
        for result in await run_audit(
            conn,
            org_id=dataset["org_id"],
            chat_id=dataset["chat_id"],
            now=dataset["now"],
            rows=50,
        )
    }

    events_queries = [
        results[name] for name in ("list_events_org", "list_events_chat", "quarantine_page")
    ]
    for result in events_queries:
        # Pruning: читаются только партиции окна, а не все месяцы истории.
        assert result.partitions_scanned, f"{result.name}: план не читает партиции events"
        assert all(name.startswith("events_") for name in result.partitions_scanned)
        assert not result.violations, f"{result.name}: Seq Scan по крупной таблице"

    assert any(result.indexes for result in events_queries), (
        "журнал должен идти по индексу хотя бы в одном плане"
    )
    assert results["list_events_org"].execution_ms < 500, "журнал организации слишком медленный"
    assert not results["list_chats"].violations
    assert not results["users_page"].violations


@needs_pg
async def test_seqscan_gate_is_green_on_prepared_data(
    dataset: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """``--fail-on-seqscan`` возвращает 0 на подготовленной базе (с индексами)."""
    args = build_parser().parse_args(
        [
            "--dsn",
            PG_DSN,
            "--rows",
            "50",
            "--now",
            str(dataset["now"]),
            "--report",
            "md",
            "--fail-on-seqscan",
        ]
    )
    code = await run_cli(args)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "EXPLAIN-аудит" in output


@needs_pg
async def test_cli_json_report_is_machine_readable(
    dataset: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """``--report json`` печатает разбираемый JSON с ожидаемыми ключами."""
    args = build_parser().parse_args(
        ["--dsn", PG_DSN, "--rows", "50", "--now", str(dataset["now"]), "--report", "json"]
    )
    assert await run_cli(args) == 0

    document = json.loads(capsys.readouterr().out)
    assert document["meta"]["org_id"] == dataset["org_id"]
    assert document["summary"]["queries"] == len(EXPECTED_QUERIES)
    assert document["violations"] == []
    assert any(query["indexes"] for query in document["queries"])
