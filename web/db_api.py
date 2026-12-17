"""Чтение данных бота из SQLite для веб-дашборда Phylax Chat Manager.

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
from urllib.parse import urlencode

import aiosqlite

from app.db.cursor import decode_after, encode_after
from app.services.feed_policy import RETENTION_SECONDS
from app.utils.settings import database_path_setting, load_local_config
from web.moderation_view import js_safe_id, platform_view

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
    """Общий ``DATABASE_PATH`` из config.py, окружения или по умолчанию.

    Относительный путь трактуется от корня репозитория (как у бота при
    запуске из корня), а не от текущего каталога процесса.
    """
    return (PROJECT_ROOT / database_path_setting(load_local_config(), os.environ)).resolve()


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


def _chat_scope(org_id: int | None) -> tuple[str, tuple[int, ...]]:
    # Unscoped/Site preview is the legacy Telegram view, never a global VK view.
    if org_id is None:
        return "c.platform = 'telegram'", ()
    if org_id <= 0:
        return "0", ()
    return "c.org_id = ? AND (c.platform = 'telegram' OR c.peer_kind = 'conversation')", (org_id,)


def _row_scope(
    alias: str, org_id: int | None, *, snapshot: bool = True
) -> tuple[str, tuple[int, ...]]:
    if org_id is None:
        return f"{alias}.platform = 'telegram'", ()
    scope, params = _chat_scope(org_id)
    if snapshot:
        scope += f" AND {_owned_snapshot(alias)}"
    return scope, params


def _owned_snapshot(alias: str) -> str:
    return f"({alias}.platform = 'telegram' OR {alias}.org_id = c.org_id)"


def _chat_join(alias: str) -> str:
    # Keep orphaned Telegram rows in the legacy unscoped projection.
    return f"LEFT JOIN chats c ON c.platform = {alias}.platform AND c.chat_id = {alias}.chat_id"


async def get_health(conn: aiosqlite.Connection) -> dict[str, Any]:
    """Счётчики по основным таблицам — доказательство, что БД реально прочитана."""
    tables: dict[str, int] = {}
    for table in _TABLES_FOR_HEALTH:
        cur = await conn.execute(f"SELECT COUNT(*) AS n FROM {table}")
        row = await cur.fetchone()
        await cur.close()
        tables[table] = int(row["n"]) if row else 0
    async with conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'vk_poll_cursor'"
    ) as cur:
        vk_schema = await cur.fetchone() is not None
    return {
        "status": "ok",
        "generated_at": _now(),
        "tables": tables,
        "platforms": {"telegram": {"schema": True}, "vk": {"schema": vk_schema}},
    }


async def list_chats(
    conn: aiosqlite.Connection, *, now: int | None = None, org_id: int | None = None
) -> list[dict[str, Any]]:
    """Все чаты с настройками и сводными счётчиками (здоровье/интеграции)."""
    timestamp = _now(now)
    scope, params = _chat_scope(org_id)
    # VK counters only follow snapshots taken in the chat's current organization.
    event_scope = f"e.platform = c.platform AND e.chat_id = c.chat_id AND {_owned_snapshot('e')}"
    cur = await conn.execute(
        f"""
        SELECT c.*,
          (SELECT COUNT(*) FROM events e WHERE {event_scope}) AS events_total,
          (SELECT COUNT(*) FROM events e WHERE {event_scope}
             AND e.verdict = 'block') AS blocks_total,
          (SELECT COUNT(*) FROM events e WHERE {event_scope}
             AND e.verdict = 'review' AND e.action NOT LIKE 'manual:%') AS quarantine_open,
          (SELECT COUNT(*) FROM warnings w WHERE w.chat_id = c.chat_id
             AND w.platform = c.platform AND {_owned_snapshot('w')}
             AND w.revoked_at IS NULL
             AND (w.expires_at IS NULL OR w.expires_at > ?)) AS warnings_active,
          (SELECT COUNT(*) FROM punishments p WHERE p.chat_id = c.chat_id
             AND p.platform = c.platform AND {_owned_snapshot('p')}
             AND p.revoked_at IS NULL AND p.kind IN ('mute', 'ban')
             AND (p.until IS NULL OR p.until > ?)) AS punishments_active,
          (SELECT COUNT(*) FROM staff s WHERE s.platform = c.platform AND s.chat_id = c.chat_id)
             AS staff_count,
          (SELECT COUNT(*) FROM seen_users u WHERE u.platform = c.platform
             AND u.chat_id = c.chat_id) AS members_seen
        FROM chats c
        WHERE {scope}
        ORDER BY c.chat_id
        """,
        (timestamp, timestamp, *params),
    )
    rows = await cur.fetchall()
    await cur.close()
    chats = [platform_view(dict(row)) for row in rows]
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
    scope, params = _chat_scope(org_id)
    cur = await conn.execute(
        f"SELECT c.* FROM chats c WHERE c.chat_id = ? AND {scope}", (chat_id, *params)
    )
    row = await cur.fetchone()
    await cur.close()
    if row is None:
        return None
    chat = platform_view(dict(row))
    chat["enabled"] = bool(chat["enabled"])

    chat["filters"] = await _chat_filters(conn, chat_id, org_id)

    cur = await conn.execute(
        f"SELECT r.text, r.updated_by, r.updated_at FROM chat_rules r {_chat_join('r')} "
        f"WHERE r.chat_id = ? AND {scope}", (chat_id, *params)
    )
    rules_row = await cur.fetchone()
    await cur.close()
    rules = dict(rules_row) if rules_row else None
    if rules and chat["platform"] == "vk":
        rules["updated_by"] = js_safe_id(rules["updated_by"])
    chat["rules"] = rules
    return chat


async def _chat_filters(
    conn: aiosqlite.Connection, chat_id: int, org_id: int | None
) -> list[dict[str, Any]]:
    scope, params = _row_scope("f", org_id, snapshot=False)
    cur = await conn.execute(
        f"SELECT f.detector, f.enabled, f.weight, f.threshold, f.options_json "
        f"FROM chat_filters f {_chat_join('f')} WHERE f.chat_id = ? AND {scope} "
        "ORDER BY f.detector", (chat_id, *params)
    )
    filters = []
    for filter_row in await cur.fetchall():
        item = dict(filter_row)
        item["enabled"] = bool(item["enabled"])
        item["options"] = json.loads(item.pop("options_json") or "{}")
        filters.append(item)
    await cur.close()
    return filters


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
    return platform_view(item)


_EVENT_DETAILS = """
    LEFT JOIN incident_texts t ON t.platform = e.platform AND t.event_id = e.id
      AND (e.platform = 'telegram' OR t.chat_id = e.chat_id)
    LEFT JOIN seen_users u ON u.platform = e.platform
      AND u.chat_id = e.chat_id AND u.user_id = e.user_id
"""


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
    scope, scope_params = _row_scope("e", org_id)
    where = [scope]
    params: list[Any] = list(scope_params)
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
    clause = f"WHERE {' AND '.join(where)}"
    source = f"FROM events e {_chat_join('e')}"

    cur = await conn.execute(f"SELECT COUNT(*) AS n {source} {clause}", params)
    total_row = await cur.fetchone()
    await cur.close()

    limit = _clamp(limit, 1, 500)
    cur = await conn.execute(
        f"""
        SELECT e.*, t.text AS incident_text, u.full_name, u.username
        {source}
        {_EVENT_DETAILS}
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
        last = rows[limit - 1]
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
    can_moderate: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Очередь ручной проверки: review-события, ещё не закрытые модератором.

    Поддерживает и legacy ``offset``, и keyset ``after``; при непустом
    курсоре offset игнорируется.
    """
    scope, scope_params = _row_scope("e", org_id)
    base = f"e.verdict = 'review' AND e.action NOT LIKE 'manual:%' AND {scope}"
    source = f"FROM events e {_chat_join('e')}"
    cur = await conn.execute(f"SELECT COUNT(*) AS n {source} WHERE {base}", scope_params)
    open_row = await cur.fetchone()
    await cur.close()
    where = [base]
    params: list[Any] = list(scope_params)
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
    feed_time = "NULL"
    feed_params: tuple[int, ...] = ()
    if can_moderate and org_id is not None and org_id > 0:
        feed_time = """(
            SELECT f.created_at FROM message_feed f
            JOIN message_feed_groups g ON g.platform = f.platform AND g.chat_id = f.chat_id
            WHERE e.platform = 'vk' AND e.message_id > 0 AND e.auto_delete_confirmed_at IS NULL
              AND c.enabled = 1 AND c.peer_kind = 'conversation'
              AND f.org_id = e.org_id AND f.platform = e.platform AND f.chat_id = e.chat_id
              AND f.message_id = e.message_id AND f.created_at > ?
        )"""
        feed_params = (_now(now) - RETENTION_SECONDS,)
    cur = await conn.execute(
        f"""
        SELECT e.*, t.text AS incident_text, u.full_name, u.username, {feed_time} AS feed_created_at
        {source}
        {_EVENT_DETAILS}
        WHERE {" AND ".join(where)}
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT ? OFFSET ?
        """,
        (*feed_params, *params, limit + 1, max(0, int(offset))),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = []
    for row in rows[:limit]:
        item = _event_row(row, quarantine=True)
        created_at = item.pop("feed_created_at")
        if created_at is not None:
            item["feed_url"] = vk_original_url(
                item["org_id"], item["chat_id"], item["message_id"], created_at,
            )
        items.append(item)
    next_cursor = None
    if has_more and items:
        last = rows[limit - 1]
        next_cursor = encode_after([last["created_at"], last["id"]])
    return {
        "open": int(open_row["n"]) if open_row else 0,
        "items": items,
        "next_cursor": next_cursor,
    }


def vk_original_url(org_id: int, chat_id: int | str, message_id: int | str, created_at: int) -> str:
    query = urlencode({
        "org_id": org_id, "chat_id": chat_id, "message_id": message_id, "created_at": created_at,
    })
    return f"/messages.html?{query}"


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
    event_scope, event_params = _row_scope("e", org_id)

    # Категории считаются за 7 дней, а KPI и график — за выбранный период.
    # Окно скана должно покрывать оба диапазона (при days < 7 — семь дней),
    # иначе пришлось бы читать всю таблицу events.
    scan_start = min(start, week_start)
    event_rows = await one(
        f"SELECT e.verdict, e.created_at, e.findings_json FROM events e {_chat_join('e')} "
        f"WHERE e.created_at >= ? AND e.created_at <= ? AND {event_scope}",
        (scan_start, timestamp, *event_params),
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

    warning_scope, warning_params = _row_scope("w", org_id)
    warnings_active = int(
        (
            await one(
                f"SELECT COUNT(*) AS n FROM warnings w {_chat_join('w')} "
                "WHERE w.revoked_at IS NULL "
                f"AND (w.expires_at IS NULL OR w.expires_at > ?) AND {warning_scope}",
                (timestamp, *warning_params),
            )
        )[0]["n"]
    )
    punishment_scope, punishment_params = _row_scope("p", org_id)
    punishments_active = int(
        (
            await one(
                f"SELECT COUNT(*) AS n FROM punishments p {_chat_join('p')} "
                "WHERE p.revoked_at IS NULL AND p.kind IN ('mute', 'ban') "
                f"AND (p.until IS NULL OR p.until > ?) AND {punishment_scope}",
                (timestamp, *punishment_params),
            )
        )[0]["n"]
    )
    user_scope, user_params = _row_scope("u", org_id, snapshot=False)
    members_seen = int(
        (
            await one(
                f"SELECT COUNT(*) AS n FROM seen_users u {_chat_join('u')} WHERE {user_scope}",
                user_params,
            )
        )[0]["n"]
    )
    vk_ingress_gap = False
    if any(chat["platform"] == "vk" for chat in chats) and await one(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'vk_poll_cursor'"
    ):
        vk_ingress_gap = bool(await one(
            "SELECT 1 FROM chats c JOIN vk_poll_cursor v ON v.group_id = c.bot_id "
            "WHERE c.org_id = ? AND c.platform = 'vk' AND c.peer_kind = 'conversation' "
            "AND v.gap_reason IS NOT NULL LIMIT 1",
            (org_id,),
        ))

    return {
        "generated_at": timestamp,
        "days": days,
        "org_id": org_id,
        "vk_ingress_gap": vk_ingress_gap,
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
                "platform": chat["platform"],
                "platform_label": chat["platform_label"],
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
    filters: list[dict[str, Any]] = []
    if chat_id is not None:
        chat_scope, chat_params = _chat_scope(org_id)
        cur = await conn.execute(
            f"SELECT 1 FROM chats c WHERE c.chat_id = ? AND {chat_scope}",
            (chat_id, *chat_params),
        )
        visible = await cur.fetchone() is not None
        await cur.close()
        if visible:
            filters = await _chat_filters(conn, chat_id, org_id)
        else:
            chat_id = None  # чужой чат: показываем только общую статистику организации

    scope, params = _row_scope("e", org_id)
    cur = await conn.execute(
        f"""
        SELECT e.rule_id, COUNT(*) AS hits FROM events e {_chat_join('e')}
        WHERE e.rule_id IS NOT NULL AND {scope}
        GROUP BY e.rule_id ORDER BY hits DESC, e.rule_id LIMIT 40
        """,
        params,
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
    """Граф связей «правило -> категория».

    Узлы и веса строятся по findings (rule_id + category), а не по числу сообщений.
    """
    scope, scope_params = _row_scope("e", org_id)
    params: list[Any] = list(scope_params)
    where = [scope]
    if chat_id is not None:
        where.append("e.chat_id = ?")
        params.append(chat_id)
    clause = f"WHERE {' AND '.join(where)}"
    cur = await conn.execute(
        f"SELECT e.findings_json FROM events e {_chat_join('e')} {clause} "
        "ORDER BY e.id DESC LIMIT ?",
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
        "sample_size": len(rows),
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
    scope, scope_params = _row_scope("u", org_id, snapshot=False)
    where_parts = [scope]
    params: list[Any] = list(scope_params)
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
    where = f"WHERE {' AND '.join(where_parts)}"
    timestamp = _now()
    limit = _clamp(limit, 1, 1000)
    cur = await conn.execute(
        f"""
        SELECT u.platform, u.chat_id, u.user_id, u.username, u.full_name,
               u.first_seen, u.last_seen, u.joined_at,
               s.role AS staff_role,
               CASE WHEN u.platform = 'telegram' THEN r.status END AS telegram_chat_status,
               (SELECT COUNT(*) FROM warnings w WHERE w.chat_id = u.chat_id
                   AND w.platform = u.platform AND {_owned_snapshot('w')}
                   AND w.user_id = u.user_id AND w.revoked_at IS NULL
                  AND (w.expires_at IS NULL OR w.expires_at > ?)) AS warnings_active,
               (SELECT COUNT(*) FROM punishments p WHERE p.chat_id = u.chat_id
                   AND p.platform = u.platform AND {_owned_snapshot('p')}
                   AND p.user_id = u.user_id AND p.revoked_at IS NULL
                  AND p.kind IN ('mute', 'ban')
                  AND (p.until IS NULL OR p.until > ?)) AS punishments_active
        FROM seen_users u
        {_chat_join('u')}
        LEFT JOIN staff s ON s.platform = u.platform
          AND s.chat_id = u.chat_id AND s.user_id = u.user_id
        LEFT JOIN chat_roles r ON r.platform = u.platform
          AND r.chat_id = u.chat_id AND r.user_id = u.user_id
        {where}
        ORDER BY u.last_seen DESC, u.chat_id DESC, u.user_id DESC
        LIMIT ?
        """,
        (timestamp, timestamp, *params, limit + 1),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = [platform_view(dict(row)) for row in rows[:limit]]
    next_cursor = None
    if has_more and items:
        last = rows[limit - 1]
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
    scope, scope_params = _row_scope("p", org_id)
    where_parts = [scope]
    params: list[Any] = list(scope_params)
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
    where = f"WHERE {' AND '.join(where_parts)}"
    limit = _clamp(limit, 1, 500)
    cur = await conn.execute(
        f"SELECT p.* FROM punishments p {_chat_join('p')} {where} "
        "ORDER BY p.created_at DESC, p.id DESC LIMIT ?",
        (*params, limit + 1),
    )
    rows = await cur.fetchall()
    await cur.close()
    has_more = len(rows) > limit
    items = [platform_view(dict(row)) for row in rows[:limit]]
    for item in items:
        if item["platform"] == "vk":
            # The reason can be a private free-text note from a command.
            item["reason"] = None
    next_cursor = None
    if has_more and items:
        last = rows[limit - 1]
        next_cursor = encode_after([last["created_at"], last["id"]])
    return {"total": len(items), "items": items, "next_cursor": next_cursor}


# === END ===
