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

from app.db.cursor import decode_after, encode_after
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


@asynccontextmanager
async def open_db_rw(db_path: Path | str) -> AsyncIterator[aiosqlite.Connection]:
    """Записываемое соединение для портала: аккаунты, сессии, коды, организации.

    WAL + ``busy_timeout``: бот и сайт пишут в одну БД, но короткими
    транзакциями, поэтому блокировки редки и разрешаются ожиданием.
    """
    conn = await aiosqlite.connect(Path(db_path))
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode = WAL")
    await conn.execute("PRAGMA busy_timeout = 5000")
    try:
        yield conn
    finally:
        await conn.close()


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _rows(rows: list[aiosqlite.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


async def _org_chat_ids(conn: aiosqlite.Connection, org_id: int | None) -> list[int]:
    if org_id is None:
        return []
    async with conn.execute("SELECT chat_id FROM chats WHERE org_id = ?", (org_id,)) as cur:
        return [int(row["chat_id"]) for row in await cur.fetchall()]


def _org_filter(column: str, org_id: int | None, chat_ids: list[int]) -> tuple[str, list[Any]]:
    """``AND column IN (...)`` для организации; пусто — фильтра нет, ``AND 0`` — нет чатов."""
    if org_id is None:
        return "", []
    if not chat_ids:
        return " AND 0", []
    placeholders = ", ".join("?" for _ in chat_ids)
    return f" AND {column} IN ({placeholders})", list(chat_ids)


async def get_health(conn: aiosqlite.Connection) -> dict[str, Any]:
    """Счётчики по основным таблицам — доказательство, что БД реально прочитана."""
    tables: dict[str, int] = {}
    for table in _TABLES_FOR_HEALTH:
        cur = await conn.execute(f"SELECT COUNT(*) AS n FROM {table}")
        row = await cur.fetchone()
        await cur.close()
        tables[table] = int(row["n"]) if row else 0
    return {"status": "ok", "generated_at": _now(), "tables": tables}


async def list_chats(
    conn: aiosqlite.Connection, *, now: int | None = None, org_id: int | None = None
) -> list[dict[str, Any]]:
    """Все чаты с настройками и сводными счётчиками (здоровье/интеграции)."""
    timestamp = _now(now)
    where = "WHERE c.org_id = ?" if org_id is not None else ""
    cur = await conn.execute(
        f"""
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
        {where}
        ORDER BY c.chat_id
        """,
        (timestamp, timestamp, *((org_id,) if org_id is not None else ())),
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
    org_id: int | None = None,
) -> dict[str, Any] | None:
    """Один чат с фильтрами и правилами чата; при ``org_id`` — только из неё."""
    if org_id is not None:
        cur = await conn.execute(
            "SELECT * FROM chats WHERE chat_id = ? AND org_id = ?", (chat_id, org_id)
        )
    else:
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


def _event_row(row: aiosqlite.Row, *, quarantine: bool = False) -> dict[str, Any]:
    item = dict(row)
    findings = _parse_findings(item.pop("findings_json", None))
    item["findings"] = findings
    item["verdict_label"] = VERDICT_LABELS.get(item["verdict"], item["verdict"])
    categories = sorted({str(f.get("category")) for f in findings if f.get("category")})
    item["categories"] = categories
    item["category"] = categories[0] if categories else None
    text = item.pop("incident_text", None)
    if not quarantine or item.get("auto_delete_confirmed_at") is None:
        item.pop("auto_delete_confirmed_at", None)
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
    after: str | None = None,
    org_id: int | None = None,
) -> dict[str, Any]:
    """Журнал инцидентов с фильтрами и пагинацией (join на текст инцидента).

    Два режима: legacy ``offset`` и keyset ``after`` (opaque-курсор из
    ``next_cursor`` предыдущего ответа). Курсор важнее offset: он переживает
    вставки новых строк и не требует дорогого ``OFFSET`` на больших журналах.
    """
    where: list[str] = []
    params: list[Any] = []
    if org_id is not None:
        where.append("e.chat_id IN (SELECT chat_id FROM chats WHERE org_id = ?)")
        params.append(org_id)
    if chat_id is not None:
        where.append("e.chat_id = ?")
        params.append(chat_id)
    if verdict:
        where.append("e.verdict = ?")
        params.append(verdict)
    if rule_id:
        where.append("e.rule_id = ?")
        params.append(rule_id)
    keyset = decode_after(after)
    if (
        keyset is not None
        and len(keyset) == 2
        and isinstance(keyset[0], int)
        and isinstance(keyset[1], int)
    ):
        where.append("(e.created_at < ? OR (e.created_at = ? AND e.id < ?))")
        params.extend([keyset[0], keyset[0], keyset[1]])
        offset = 0
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM events e {clause}", params)
    total_row = await cur.fetchone()
    await cur.close()

    limit = _clamp(limit, 1, 500)
    cur = await conn.execute(
        f"""
        SELECT e.*, t.text AS incident_text, u.full_name, u.username
        FROM events e
        LEFT JOIN incident_texts t ON t.event_id = e.id
        LEFT JOIN seen_users u ON u.chat_id = e.chat_id AND u.user_id = e.user_id
        {clause}
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit + 1, max(0, int(offset))),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = [_event_row(row) for row in rows[:limit]]
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_after([last["created_at"], last["id"]])
    return {
        "total": int(total_row["n"]) if total_row else 0,
        "items": items,
        "next_cursor": next_cursor,
    }


async def list_quarantine(
    conn: aiosqlite.Connection,
    *,
    limit: int = 100,
    offset: int = 0,
    after: str | None = None,
    org_id: int | None = None,
) -> dict[str, Any]:
    """Очередь ручной проверки: review-события, ещё не закрытые модератором.

    Поддерживает и legacy ``offset``, и keyset ``after``; при непустом
    курсоре offset игнорируется.
    """
    org_clause, org_params = _org_filter("e.chat_id", org_id, await _org_chat_ids(conn, org_id))
    base = f"e.verdict = 'review' AND e.action NOT LIKE 'manual:%'{org_clause}"
    cur = await conn.execute(f"SELECT COUNT(*) AS n FROM events e WHERE {base}", org_params)
    open_row = await cur.fetchone()
    await cur.close()
    where = [base]
    params: list[Any] = list(org_params)
    keyset = decode_after(after)
    if (
        keyset is not None
        and len(keyset) == 2
        and isinstance(keyset[0], int)
        and isinstance(keyset[1], int)
    ):
        where.append("(e.created_at < ? OR (e.created_at = ? AND e.id < ?))")
        params.extend([keyset[0], keyset[0], keyset[1]])
        offset = 0
    limit = _clamp(limit, 1, 500)
    cur = await conn.execute(
        f"""
        SELECT e.*, t.text AS incident_text, u.full_name, u.username
        FROM events e
        LEFT JOIN incident_texts t ON t.event_id = e.id
        LEFT JOIN seen_users u ON u.chat_id = e.chat_id AND u.user_id = e.user_id
        WHERE {" AND ".join(where)}
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, limit + 1, max(0, int(offset))),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = [_event_row(row, quarantine=True) for row in rows[:limit]]
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_after([last["created_at"], last["id"]])
    return {
        "open": int(open_row["n"]) if open_row else 0,
        "items": items,
        "next_cursor": next_cursor,
    }


async def dashboard_stats(
    conn: aiosqlite.Connection,
    *,
    days: int = 14,
    now: int | None = None,
    org_id: int | None = None,
) -> dict[str, Any]:
    """Агрегаты для страницы «Обзор»: KPI, поток по дням, вердикты, категории.

    При ``org_id`` учитываются только чаты организации; новый аккаунт без
    привязанных чатов получает нули и пустой список чатов.
    """
    timestamp = _now(now)
    days = _clamp(days, 1, 90)
    start = timestamp - days * 86400
    week_start = timestamp - 7 * 86400

    async def one(sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        cur = await conn.execute(sql, params)
        rows = await cur.fetchall()
        await cur.close()
        return rows

    chats = await list_chats(conn, now=timestamp, org_id=org_id)
    chat_ids = [int(chat["chat_id"]) for chat in chats]
    org_clause, org_params = _org_filter("chat_id", org_id, chat_ids)

    # Категории считаются за 7 дней, а KPI и график — за выбранный период.
    # Окно скана должно покрывать оба диапазона (при days < 7 — семь дней),
    # иначе пришлось бы читать всю таблицу events.
    scan_start = min(start, week_start)
    event_rows = await one(
        f"SELECT verdict, created_at, findings_json FROM events WHERE created_at >= ?{org_clause}",
        (scan_start, *org_params),
    )
    verdicts: Counter[str] = Counter()
    daily_buckets: dict[int, dict[str, int]] = {}
    for row in event_rows:
        created_at = int(row["created_at"])
        if not start <= created_at <= timestamp:
            continue
        verdict = str(row["verdict"])
        verdicts[verdict] += 1
        day = created_at // 86400
        bucket = daily_buckets.setdefault(day, {"total": 0, "blocks": 0, "reviews": 0})
        bucket["total"] += 1
        if verdict == "block":
            bucket["blocks"] += 1
        elif verdict == "review":
            bucket["reviews"] += 1

    first_day = start // 86400
    today_day = timestamp // 86400
    daily = []
    for day in range(first_day, today_day + 1):
        bucket = daily_buckets.get(day, {})
        # Бакеты — по суткам UTC, поэтому и подпись считается в UTC:
        # иначе на сервере с отрицательным смещением подпись съезжала на день.
        date = dt.datetime.fromtimestamp(day * 86400, tz=dt.timezone.utc).strftime("%d.%m")
        daily.append(
            {
                "day": day,
                "date": date,
                "bucket_start": max(start, day * 86400),
                "bucket_end": min(timestamp + 1, (day + 1) * 86400),
                "total": int(bucket.get("total", 0)),
                "blocks": int(bucket.get("blocks", 0)),
                "reviews": int(bucket.get("reviews", 0)),
            }
        )

    # Категории нарушений за 7 дней: считаем по findings_json событий окна.
    category_counter: Counter[str] = Counter()
    for row in event_rows:
        if int(row["created_at"]) < week_start:
            continue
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

    warnings_active = int(
        (
            await one(
                "SELECT COUNT(*) AS n FROM warnings WHERE revoked_at IS NULL "
                f"AND (expires_at IS NULL OR expires_at > ?){org_clause}",
                (timestamp, *org_params),
            )
        )[0]["n"]
    )
    punishments_active = int(
        (
            await one(
                "SELECT COUNT(*) AS n FROM punishments WHERE revoked_at IS NULL "
                f"AND kind IN ('mute', 'ban') AND (until IS NULL OR until > ?){org_clause}",
                (timestamp, *org_params),
            )
        )[0]["n"]
    )
    members_seen = int(
        (
            await one(
                f"SELECT COUNT(*) AS n FROM seen_users WHERE 1=1{org_clause}",
                tuple(org_params),
            )
        )[0]["n"]
    )

    return {
        "generated_at": timestamp,
        "days": days,
        "org_id": org_id,
        "kpis": {
            "events_total": sum(verdicts.values()),
            "chats_total": len(chats),
            "chats_linked": len(chats),
            "chats_enabled": sum(1 for chat in chats if chat["enabled"]),
            "block_total": verdicts.get("block", 0),
            "review_total": verdicts.get("review", 0),
            "allow_total": verdicts.get("allow", 0),
            "warnings_active": warnings_active,
            "punishments_active": punishments_active,
            "members_seen": members_seen,
        },
        "verdicts": {
            "allow": verdicts.get("allow", 0),
            "review": verdicts.get("review", 0),
            "block": verdicts.get("block", 0),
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


async def list_rules(
    conn: aiosqlite.Connection, *, chat_id: int | None = None, org_id: int | None = None
) -> dict[str, Any]:
    """Правила: фильтры чата (если задан) + топ сработавших правил по событиям."""
    if org_id is not None and chat_id is not None:
        if chat_id not in await _org_chat_ids(conn, org_id):
            chat_id = None  # чужой чат: показываем только общую статистику организации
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

    org_clause, org_params = _org_filter("e.chat_id", org_id, await _org_chat_ids(conn, org_id))
    cur = await conn.execute(
        f"""
        SELECT rule_id, COUNT(*) AS hits FROM events e
        WHERE rule_id IS NOT NULL{org_clause}
        GROUP BY rule_id ORDER BY hits DESC, rule_id LIMIT 40
        """,
        tuple(org_params),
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
    conn: aiosqlite.Connection,
    *,
    chat_id: int | None = None,
    limit: int = 60,
    org_id: int | None = None,
) -> dict[str, Any]:
    """Граф связей «правило -> категория -> событие».

    Узлы строятся из фактических findings (rule_id + category), рёбра —
    сколько раз правило привело к событию этой категории. Это реальная
    альтернатива синтетическому графу мошенников в демо-сайте.
    """
    params: list[Any] = []
    where: list[str] = []
    if org_id is not None:
        where.append("chat_id IN (SELECT chat_id FROM chats WHERE org_id = ?)")
        params.append(org_id)
    if chat_id is not None:
        where.append("chat_id = ?")
        params.append(chat_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    cur = await conn.execute(
        f"SELECT id, findings_json, verdict FROM events {clause} ORDER BY id DESC LIMIT ?",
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

    # Порядок рёбер детерминирован: вес по убыванию, затем ключ (паритет с PG).
    ordered = sorted(edges.items(), key=lambda item: (-item[1], item[0]))
    edge_items = [
        {"source": source, "target": target, "weight": weight}
        for (source, target), weight in ordered
    ]
    return {
        "chat_id": chat_id,
        "nodes": sorted(nodes.values(), key=lambda n: (-n["weight"], n["id"])),
        "edges": edge_items,
        "node_count": len(nodes),
        "edge_count": len(edge_items),
    }


async def list_users(
    conn: aiosqlite.Connection,
    *,
    chat_id: int | None = None,
    limit: int = 200,
    after: str | None = None,
    org_id: int | None = None,
) -> dict[str, Any]:
    """Участники (seen_users), активные наказания и отдельные роли чата и штата.

    Keyset-курсор ``after`` строится по ``(last_seen, chat_id, user_id)`` —
    это полный ключ сортировки, поэтому страницы не перекрываются при
    одинаковых ``last_seen`` у разных людей.
    """
    where_parts: list[str] = []
    params: list[Any] = []
    if org_id is not None:
        where_parts.append("u.chat_id IN (SELECT chat_id FROM chats WHERE org_id = ?)")
        params.append(org_id)
    if chat_id is not None:
        where_parts.append("u.chat_id = ?")
        params.append(chat_id)
    keyset = decode_after(after)
    if keyset is not None and len(keyset) == 3 and all(isinstance(value, int) for value in keyset):
        where_parts.append(
            "(u.last_seen < ? OR (u.last_seen = ? AND (u.chat_id < ? OR "
            "(u.chat_id = ? AND u.user_id < ?))))"
        )
        params.extend([keyset[0], keyset[0], keyset[1], keyset[1], keyset[2]])
    where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    timestamp = _now()
    limit = _clamp(limit, 1, 1000)
    cur = await conn.execute(
        f"""
        SELECT u.chat_id, u.user_id, u.username, u.full_name,
               u.first_seen, u.last_seen, u.joined_at,
               s.role AS staff_role,
               r.status AS telegram_chat_status,
               (SELECT COUNT(*) FROM warnings w WHERE w.chat_id = u.chat_id
                  AND w.user_id = u.user_id AND w.revoked_at IS NULL
                  AND (w.expires_at IS NULL OR w.expires_at > ?)) AS warnings_active,
               (SELECT COUNT(*) FROM punishments p WHERE p.chat_id = u.chat_id
                  AND p.user_id = u.user_id AND p.revoked_at IS NULL
                  AND p.kind IN ('mute', 'ban')
                  AND (p.until IS NULL OR p.until > ?)) AS punishments_active
        FROM seen_users u
        LEFT JOIN staff s ON s.chat_id = u.chat_id AND s.user_id = u.user_id
        LEFT JOIN chat_roles r ON r.chat_id = u.chat_id AND r.user_id = u.user_id
        {where}
        ORDER BY u.last_seen DESC, u.chat_id DESC, u.user_id DESC
        LIMIT ?
        """,
        (timestamp, timestamp, *params, limit + 1),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = _rows(rows[:limit])
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_after([last["last_seen"], last["chat_id"], last["user_id"]])
    return {"total": len(items), "items": items, "next_cursor": next_cursor}


async def list_punishments(
    conn: aiosqlite.Connection,
    *,
    chat_id: int | None = None,
    limit: int = 100,
    after: str | None = None,
    org_id: int | None = None,
) -> dict[str, Any]:
    """Реестр наказаний (авто и ручных), сначала новые."""
    where_parts: list[str] = []
    params: list[Any] = []
    if org_id is not None:
        where_parts.append("p.chat_id IN (SELECT chat_id FROM chats WHERE org_id = ?)")
        params.append(org_id)
    if chat_id is not None:
        where_parts.append("p.chat_id = ?")
        params.append(chat_id)
    keyset = decode_after(after)
    if (
        keyset is not None
        and len(keyset) == 2
        and isinstance(keyset[0], int)
        and isinstance(keyset[1], int)
    ):
        where_parts.append("(p.created_at < ? OR (p.created_at = ? AND p.id < ?))")
        params.extend([keyset[0], keyset[0], keyset[1]])
    where = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
    limit = _clamp(limit, 1, 500)
    cur = await conn.execute(
        f"SELECT p.* FROM punishments p {where} ORDER BY p.created_at DESC, p.id DESC LIMIT ?",
        (*params, limit + 1),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = _rows(rows[:limit])
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = encode_after([last["created_at"], last["id"]])
    return {"total": len(items), "items": items, "next_cursor": next_cursor}


# === END ===
