"""Чтение данных бота из SQLite для веб-дашборда «Щит-Контур».

Модуль только читает базу (``PRAGMA query_only = ON``) и отдаёт простые
JSON-сериализуемые структуры. Никакой бизнес-логики модерации здесь нет:
это тонкий адаптер «таблицы бота -> ответы API», чтобы сайт показывал
реальные данные ``data/bot.db`` вместо синтетических заглушек.

Соединение не кешируется между запросами (каждый запрос открывает своё),
это безопасно для SQLite в режиме WAL и не плодит долгоживущих хендлов.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from app.db.database import DEFAULT_DB_PATH

PROJECT_ROOT = Path(__file__).resolve().parents[1]

VERDICT_LABELS = {
    "allow": "Разрешено",
    "review": "Карантин",
    "block": "Заблокировано",
}

# Совпадает с app.analysis.base.Category; подписи — как в интерфейсе сайта.
CATEGORY_LABELS = {
    "RECRUITMENT": "Вербовка / дропперство",
    "EXTREMISM": "Экстремизм",
    "VIOLENCE": "Насилие и угрозы",
    "ILLEGAL_GOODS": "Запрещённые товары",
    "SCAM": "Фишинг и мошенничество",
    "SELF_HARM": "Самоповреждение",
    "PRIVACY": "Приватность / доксинг",
    "SPAM": "Спам и реклама",
    "SUSPICIOUS": "Подозрительное",
}

_TABLES_FOR_HEALTH = (
    "chats",
    "chat_filters",
    "warnings",
    "events",
    "seen_users",
    "punishments",
    "staff",
    "reports",
    "immunities",
    "lockdowns",
)


def default_db_path() -> Path:
    """Путь к БД: ``DATABASE_PATH`` из окружения либо ``data/bot.db`` проекта.

    Относительный путь трактуется от корня репозитория (как у бота при
    запуске из корня), а не от текущего каталога процесса.
    """
    raw = os.environ.get("DATABASE_PATH")
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()
    return DEFAULT_DB_PATH


@asynccontextmanager
async def open_db(db_path: Path | str) -> AsyncIterator[aiosqlite.Connection]:
    """Открыть соединение только для чтения с разумным таймаутом блокировки."""
    conn = await aiosqlite.connect(Path(db_path))
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA query_only = ON")
    await conn.execute("PRAGMA busy_timeout = 5000")
    try:
        yield conn
    finally:
        await conn.close()


def _now(now: int | None = None) -> int:
    return int(time.time()) if now is None else int(now)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _rows(rows: list[aiosqlite.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


async def get_health(conn: aiosqlite.Connection) -> dict[str, Any]:
    """Счётчики по основным таблицам — доказательство, что БД реально прочитана."""
    tables: dict[str, int] = {}
    for table in _TABLES_FOR_HEALTH:
        cur = await conn.execute(f"SELECT COUNT(*) AS n FROM {table}")
        row = await cur.fetchone()
        await cur.close()
        tables[table] = int(row["n"]) if row else 0
    return {"status": "ok", "generated_at": _now(), "tables": tables}


async def list_chats(conn: aiosqlite.Connection, *, now: int | None = None) -> list[dict[str, Any]]:
    """Все чаты с настройками и сводными счётчиками (здоровье/интеграции)."""
    timestamp = _now(now)
    cur = await conn.execute(
        """
        SELECT c.*,
          (SELECT COUNT(*) FROM events e WHERE e.chat_id = c.chat_id) AS events_total,
          (SELECT COUNT(*) FROM events e WHERE e.chat_id = c.chat_id
             AND e.verdict = 'block') AS blocks_total,
          (SELECT COUNT(*) FROM events e WHERE e.chat_id = c.chat_id
             AND e.verdict = 'review' AND e.action NOT LIKE 'manual:%') AS quarantine_open,
          (SELECT COUNT(*) FROM warnings w WHERE w.chat_id = c.chat_id
             AND w.revoked_at IS NULL
             AND (w.expires_at IS NULL OR w.expires_at > ?)) AS warnings_active,
          (SELECT COUNT(*) FROM punishments p WHERE p.chat_id = c.chat_id
             AND p.revoked_at IS NULL AND p.kind IN ('mute', 'ban')
             AND (p.until IS NULL OR p.until > ?)) AS punishments_active,
          (SELECT COUNT(*) FROM staff s WHERE s.chat_id = c.chat_id) AS staff_count,
          (SELECT COUNT(*) FROM seen_users u WHERE u.chat_id = c.chat_id) AS members_seen
        FROM chats c
        ORDER BY c.chat_id
        """,
        (timestamp, timestamp),
    )
    rows = await cur.fetchall()
    await cur.close()
    chats = _rows(rows)
    for chat in chats:
        chat["enabled"] = bool(chat["enabled"])
    return chats


async def get_chat(
    conn: aiosqlite.Connection,
    chat_id: int,
    *,
    now: int | None = None,  # noqa: ARG001
) -> dict[str, Any] | None:
    """Один чат с фильтрами и правилами чата."""
    cur = await conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,))
    row = await cur.fetchone()
    await cur.close()
    if row is None:
        return None
    chat = dict(row)
    chat["enabled"] = bool(chat["enabled"])

    cur = await conn.execute(
        "SELECT detector, enabled, weight, threshold, options_json "
        "FROM chat_filters WHERE chat_id = ? ORDER BY detector",
        (chat_id,),
    )
    filters = []
    for filter_row in await cur.fetchall():
        item = dict(filter_row)
        item["enabled"] = bool(item["enabled"])
        item["options"] = json.loads(item.pop("options_json") or "{}")
        filters.append(item)
    await cur.close()
    chat["filters"] = filters

    cur = await conn.execute(
        "SELECT text, updated_by, updated_at FROM chat_rules WHERE chat_id = ?", (chat_id,)
    )
    rules_row = await cur.fetchone()
    await cur.close()
    chat["rules"] = dict(rules_row) if rules_row else None
    return chat


def _parse_findings(raw: str | None) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _event_row(row: aiosqlite.Row) -> dict[str, Any]:
    item = dict(row)
    findings = _parse_findings(item.pop("findings_json", None))
    item["findings"] = findings
    item["verdict_label"] = VERDICT_LABELS.get(item["verdict"], item["verdict"])
    categories = sorted({str(f.get("category")) for f in findings if f.get("category")})
    item["categories"] = categories
    item["category"] = categories[0] if categories else None
    text = item.pop("incident_text", None)
    item["text"] = text
    return item


async def list_events(
    conn: aiosqlite.Connection,
    *,
    chat_id: int | None = None,
    verdict: str | None = None,
    rule_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Журнал инцидентов с фильтрами и пагинацией (join на текст инцидента)."""
    where: list[str] = []
    params: list[Any] = []
    if chat_id is not None:
        where.append("e.chat_id = ?")
        params.append(chat_id)
    if verdict:
        where.append("e.verdict = ?")
        params.append(verdict)
    if rule_id:
        where.append("e.rule_id = ?")
        params.append(rule_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM events e {clause}", params)
    total_row = await cur.fetchone()
    await cur.close()

    cur = await conn.execute(
        f"""
        SELECT e.*, t.text AS incident_text
        FROM events e
        LEFT JOIN incident_texts t ON t.event_id = e.id
        {clause}
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, _clamp(limit, 1, 500), max(0, int(offset))),
    )
    items = [_event_row(row) for row in await cur.fetchall()]
    await cur.close()
    return {"total": int(total_row["n"]) if total_row else 0, "items": items}


async def list_quarantine(conn: aiosqlite.Connection, *, limit: int = 100) -> dict[str, Any]:
    """Очередь ручной проверки: review-события, ещё не закрытые модератором."""
    cur = await conn.execute(
        """
        SELECT e.*, t.text AS incident_text
        FROM events e
        LEFT JOIN incident_texts t ON t.event_id = e.id
        WHERE e.verdict = 'review' AND e.action NOT LIKE 'manual:%'
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT ?
        """,
        (_clamp(limit, 1, 500),),
    )
    items = [_event_row(row) for row in await cur.fetchall()]
    await cur.close()
    return {"open": len(items), "items": items}


async def dashboard_stats(
    conn: aiosqlite.Connection,
    *,
    days: int = 14,
    now: int | None = None,
) -> dict[str, Any]:
    """Агрегаты для страницы «Обзор»: KPI, поток по дням, вердикты, категории."""
    timestamp = _now(now)
    days = _clamp(days, 1, 90)
    start = timestamp - days * 86400

    async def one(sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        cur = await conn.execute(sql, params)
        rows = await cur.fetchall()
        await cur.close()
        return rows

    counters = (
        await one(
            """
        SELECT
          (SELECT COUNT(*) FROM events) AS events_total,
          (SELECT COUNT(*) FROM chats) AS chats_total,
          (SELECT COUNT(*) FROM chats WHERE enabled = 1) AS chats_enabled,
          (SELECT COUNT(*) FROM events WHERE verdict = 'block') AS block_total,
          (SELECT COUNT(*) FROM events WHERE verdict = 'review') AS review_total,
          (SELECT COUNT(*) FROM events WHERE verdict = 'allow') AS allow_total,
          (SELECT COUNT(*) FROM warnings WHERE revoked_at IS NULL
             AND (expires_at IS NULL OR expires_at > ?)) AS warnings_active,
          (SELECT COUNT(*) FROM punishments WHERE revoked_at IS NULL
             AND kind IN ('mute', 'ban')
             AND (until IS NULL OR until > ?)) AS punishments_active,
          (SELECT COUNT(*) FROM seen_users) AS members_seen
        """,
            (timestamp, timestamp),
        )
    )[0]

    # Поток по дням: количество событий в каждый день окна.
    daily_rows = await one(
        """
        SELECT CAST(created_at / 86400 AS INTEGER) AS day,
               COUNT(*) AS total,
               SUM(CASE WHEN verdict = 'block' THEN 1 ELSE 0 END) AS blocks,
               SUM(CASE WHEN verdict = 'review' THEN 1 ELSE 0 END) AS reviews
        FROM events WHERE created_at >= ?
        GROUP BY day ORDER BY day
        """,
        (start,),
    )
    buckets = {int(row["day"]): row for row in daily_rows}
    first_day = start // 86400
    today_day = timestamp // 86400
    daily = []
    for day in range(first_day, today_day + 1):
        bucket = buckets.get(day)
        date = dt.datetime.fromtimestamp(day * 86400).strftime("%d.%m")
        daily.append(
            {
                "day": day,
                "date": date,
                "total": int(bucket["total"]) if bucket else 0,
                "blocks": int(bucket["blocks"] or 0) if bucket else 0,
                "reviews": int(bucket["reviews"] or 0) if bucket else 0,
            }
        )

    # Категории нарушений за 7 дней: считаем по findings_json всех событий.
    week_rows = await one(
        "SELECT findings_json FROM events WHERE created_at >= ?", (timestamp - 7 * 86400,)
    )
    category_counter: Counter[str] = Counter()
    for row in week_rows:
        for finding in _parse_findings(row["findings_json"]):
            category = finding.get("category")
            if category:
                category_counter[str(category)] += 1
    categories = []
    total_findings = sum(category_counter.values()) or 1
    for code, count in category_counter.most_common():
        categories.append(
            {
                "code": code,
                "label": CATEGORY_LABELS.get(code, code),
                "count": count,
                "pct": round(count * 100 / total_findings),
            }
        )

    chats = await list_chats(conn, now=timestamp)
    return {
        "generated_at": timestamp,
        "days": days,
        "kpis": {
            "events_total": int(counters["events_total"]),
            "chats_total": int(counters["chats_total"]),
            "chats_enabled": int(counters["chats_enabled"]),
            "block_total": int(counters["block_total"]),
            "review_total": int(counters["review_total"]),
            "allow_total": int(counters["allow_total"]),
            "warnings_active": int(counters["warnings_active"]),
            "punishments_active": int(counters["punishments_active"]),
            "members_seen": int(counters["members_seen"]),
        },
        "verdicts": {
            "allow": int(counters["allow_total"]),
            "review": int(counters["review_total"]),
            "block": int(counters["block_total"]),
        },
        "daily": daily,
        "categories": categories,
        "chats": [
            {
                "chat_id": chat["chat_id"],
                "title": chat["title"],
                "enabled": chat["enabled"],
                "mode": chat["mode"],
                "events_total": chat["events_total"],
                "blocks_total": chat["blocks_total"],
                "quarantine_open": chat["quarantine_open"],
                "staff_count": chat["staff_count"],
                "members_seen": chat["members_seen"],
            }
            for chat in chats
        ],
    }


async def list_rules(conn: aiosqlite.Connection, *, chat_id: int | None = None) -> dict[str, Any]:
    """Правила: фильтры чата (если задан) + топ сработавших правил по событиям."""
    filters: list[dict[str, Any]] = []
    if chat_id is not None:
        cur = await conn.execute(
            "SELECT detector, enabled, weight, threshold, options_json "
            "FROM chat_filters WHERE chat_id = ? ORDER BY detector",
            (chat_id,),
        )
        for row in await cur.fetchall():
            item = dict(row)
            item["enabled"] = bool(item["enabled"])
            item["options"] = json.loads(item.pop("options_json") or "{}")
            filters.append(item)
        await cur.close()

    cur = await conn.execute(
        """
        SELECT rule_id, COUNT(*) AS hits FROM events
        WHERE rule_id IS NOT NULL
        GROUP BY rule_id ORDER BY hits DESC, rule_id LIMIT 40
        """
    )
    top_rules = [
        {"rule_id": row["rule_id"], "hits": int(row["hits"])} for row in await cur.fetchall()
    ]
    await cur.close()

    # Справочник правил из rules.json (если файл на месте) — только метаданные.
    catalog: dict[str, Any] = {}
    rules_path = PROJECT_ROOT / "app" / "analysis" / "data" / "rules.json"
    if rules_path.exists():
        try:
            document = json.loads(rules_path.read_text(encoding="utf-8"))
            raw_rules = document.get("rules", document) if isinstance(document, dict) else document
            if isinstance(raw_rules, list):
                for rule in raw_rules:
                    if isinstance(rule, dict) and rule.get("id"):
                        catalog[str(rule["id"])] = {
                            "id": rule.get("id"),
                            "category": rule.get("category"),
                            "severity": rule.get("severity"),
                            "score": rule.get("score"),
                        }
        except (OSError, ValueError):
            catalog = {}
    for item in top_rules:
        item["catalog"] = catalog.get(item["rule_id"])

    return {
        "chat_id": chat_id,
        "filters": filters,
        "top_rules": top_rules,
        "catalog_size": len(catalog),
    }


async def link_graph(
    conn: aiosqlite.Connection, *, chat_id: int | None = None, limit: int = 60
) -> dict[str, Any]:
    """Граф связей «правило -> категория -> событие».

    Узлы строятся из фактических findings (rule_id + category), рёбра —
    сколько раз правило привело к событию этой категории. Это реальная
    альтернатива синтетическому графу мошенников в демо-сайте.
    """
    params: list[Any] = []
    where = ""
    if chat_id is not None:
        where = "WHERE chat_id = ?"
        params.append(chat_id)
    cur = await conn.execute(
        f"SELECT id, findings_json, verdict FROM events {where} ORDER BY id DESC LIMIT ?",
        (*params, _clamp(limit, 1, 500)),
    )
    rows = await cur.fetchall()
    await cur.close()

    nodes: dict[str, dict[str, Any]] = {}
    edges: Counter[tuple[str, str]] = Counter()

    def add_node(key: str, kind: str, label: str) -> None:
        nodes.setdefault(key, {"id": key, "type": kind, "label": label, "weight": 0})

    for row in rows:
        for finding in _parse_findings(row["findings_json"]):
            rule_id = finding.get("rule_id")
            category = finding.get("category")
            if not rule_id or not category:
                continue
            rule_key = f"rule:{rule_id}"
            cat_key = f"cat:{category}"
            add_node(rule_key, "rule", str(rule_id))
            add_node(cat_key, "category", CATEGORY_LABELS.get(str(category), str(category)))
            nodes[rule_key]["weight"] += 1
            nodes[cat_key]["weight"] += 1
            edges[(rule_key, cat_key)] += 1

    edge_items = [
        {"source": source, "target": target, "weight": weight}
        for (source, target), weight in edges.most_common()
    ]
    return {
        "chat_id": chat_id,
        "nodes": sorted(nodes.values(), key=lambda n: (-n["weight"], n["id"])),
        "edges": edge_items,
        "node_count": len(nodes),
        "edge_count": len(edge_items),
    }


async def list_users(
    conn: aiosqlite.Connection, *, chat_id: int | None = None, limit: int = 200
) -> dict[str, Any]:
    """Участники (seen_users) + активные наказания и роль в штате."""
    where = ""
    params: list[Any] = []
    if chat_id is not None:
        where = "WHERE u.chat_id = ?"
        params.append(chat_id)
    timestamp = _now()
    cur = await conn.execute(
        f"""
        SELECT u.chat_id, u.user_id, u.username, u.full_name,
               u.first_seen, u.last_seen, u.joined_at,
               s.role AS staff_role,
               (SELECT COUNT(*) FROM warnings w WHERE w.chat_id = u.chat_id
                  AND w.user_id = u.user_id AND w.revoked_at IS NULL
                  AND (w.expires_at IS NULL OR w.expires_at > ?)) AS warnings_active,
               (SELECT COUNT(*) FROM punishments p WHERE p.chat_id = u.chat_id
                  AND p.user_id = u.user_id AND p.revoked_at IS NULL
                  AND p.kind IN ('mute', 'ban')
                  AND (p.until IS NULL OR p.until > ?)) AS punishments_active
        FROM seen_users u
        LEFT JOIN staff s ON s.chat_id = u.chat_id AND s.user_id = u.user_id
        {where}
        ORDER BY u.last_seen DESC
        LIMIT ?
        """,
        (timestamp, timestamp, *params, _clamp(limit, 1, 1000)),
    )
    items = _rows(await cur.fetchall())
    await cur.close()
    return {"total": len(items), "items": items}


async def list_punishments(
    conn: aiosqlite.Connection, *, chat_id: int | None = None, limit: int = 100
) -> dict[str, Any]:
    """Реестр наказаний (авто и ручных), сначала новые."""
    where = ""
    params: list[Any] = []
    if chat_id is not None:
        where = "WHERE chat_id = ?"
        params.append(chat_id)
    cur = await conn.execute(
        f"SELECT * FROM punishments {where} ORDER BY created_at DESC, id DESC LIMIT ?",
        (*params, _clamp(limit, 1, 500)),
    )
    items = _rows(await cur.fetchall())
    await cur.close()
    return {"total": len(items), "items": items}


# === END ===
