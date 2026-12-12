"""Тесты заполнения ``incident_texts`` генератором ``bench.synthetic``.

Живой PostgreSQL не нужен: используется заглушка соединения, которая
запоминает ``executemany``/``execute`` и их аргументы. Проверяем, что тексты
пишутся только для флаговых событий в окне хранения, что PG-путь формирует
один запрос на пачку и что выключатель ``incident_texts`` работает.
"""

from __future__ import annotations

from typing import Any

import pytest

from bench import synthetic
from bench.synthetic import SyntheticConfig, data_profile, generate_rows, populate_pg


class FakePgConnection:
    """Минимальная заглушка asyncpg: запоминает вставки и их параметры."""

    def __init__(self) -> None:
        self.batch_inserts: list[tuple[str, list[tuple[Any, ...]]]] = []
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        self.batch_inserts.append((sql, list(rows)))

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append((sql, args))
        if len(args) == 3:
            return f"INSERT 0 {len(args[2])}"
        return "INSERT 0 0"

    @property
    def incident_calls(self) -> list[tuple[str, tuple[Any, ...]]]:
        """Только запросы к ``incident_texts``."""
        return [(sql, args) for sql, args in self.statements if "incident_texts" in sql]


def _cfg(**overrides: Any) -> SyntheticConfig:
    params: dict[str, Any] = {
        "chats": 6,
        "events_per_chat": 25,
        "users_per_chat": 4,
        "seed": 11,
        "days": 10,
        "now": 1_700_000_000,
    }
    params.update(overrides)
    return SyntheticConfig(**params)


def _event_texts(cfg: SyntheticConfig, *, batch: int = 10) -> list[dict[str, Any]]:
    """Собрать тексты, которые генератор прикладывает к событиям."""
    out: list[dict[str, Any]] = []
    for table, _columns, rows in generate_rows(cfg, batch=batch):
        if table != "events":
            continue
        out.extend(row for row in rows if row.get("incident_text"))
    return out


def test_texts_only_for_flagged_events() -> None:
    """Текст есть только у review/block и всегда непустой."""
    texts = _event_texts(_cfg())
    assert texts, "генератор должен создавать тексты инцидентов"
    for row in texts:
        assert row["verdict"] in {"review", "block"}
        assert row["rule_id"]  # флаговое событие всегда с правилом
        assert isinstance(row["incident_text"], str)
        assert row["incident_text"].strip()


def test_texts_cover_flagged_share() -> None:
    """Тексты есть у всех флаговых событий в окне хранения."""
    cfg = _cfg(incident_texts_days=0)  # 0 -> весь диапазон days
    flagged = 0
    texts = 0
    for table, _columns, rows in generate_rows(cfg, batch=16):
        if table != "events":
            continue
        for row in rows:
            if row["verdict"] in {"review", "block"}:
                flagged += 1
                if row.get("incident_text"):
                    texts += 1
    assert flagged > 0
    assert texts == flagged


def test_window_limits_text_volume() -> None:
    """``incident_texts_days`` сужает объём: только свежие инциденты."""
    full = len(_event_texts(_cfg(incident_texts_days=0)))
    recent = len(_event_texts(_cfg(incident_texts_days=1)))
    assert 0 < recent < full


def test_incident_texts_can_be_disabled() -> None:
    """Флаг ``incident_texts=False`` не добавляет текстов вовсе."""
    assert _event_texts(_cfg(incident_texts=False)) == []


async def test_populate_pg_inserts_texts_in_one_statement_per_batch() -> None:
    """PG-путь пишет тексты пачки одним запросом и считает их в итогах."""
    cfg = _cfg()
    expected = len(_event_texts(cfg))
    assert expected > 0

    conn = FakePgConnection()
    result = await populate_pg(conn, cfg, batch=7)

    calls = conn.incident_calls
    assert calls, "ожидался INSERT INTO incident_texts"
    assert all("unnest(" in sql for sql, _args in calls)
    assert result.inserted["incident_texts"] == expected

    sent = 0
    for _sql, args in calls:
        chat_ids, message_ids, texts = args
        assert len(chat_ids) == len(message_ids) == len(texts)
        assert all(isinstance(value, int) for value in chat_ids)
        assert all(isinstance(value, int) for value in message_ids)
        assert all(isinstance(value, str) and value.strip() for value in texts)
        sent += len(texts)
    assert sent == expected

    # У каждого запроса уникальные пары (chat_id, message_id) — JOIN не размножит строки.
    pairs = {
        (chat_id, message_id)
        for _sql, (chat_ids, message_ids, _texts) in calls
        for chat_id, message_id in zip(chat_ids, message_ids, strict=True)
    }
    assert len(pairs) == expected


async def test_populate_pg_skips_texts_when_disabled() -> None:
    """При ``incident_texts=False`` запросов к таблице текстов нет."""
    conn = FakePgConnection()
    result = await populate_pg(conn, _cfg(incident_texts=False), batch=7)

    assert conn.incident_calls == []
    assert result.inserted["incident_texts"] == 0
    assert result.inserted["events"] == 6 * 25


async def test_insert_incident_texts_noop_without_texts() -> None:
    """Нет текстов в пачке — нет и запроса в БД."""
    conn = FakePgConnection()
    rows = [{"chat_id": 1, "message_id": 2, "verdict": "allow", "rule_id": None}]
    assert await synthetic.insert_incident_texts(conn, rows) == 0
    assert conn.statements == []


def test_data_profile_reports_incident_texts() -> None:
    """Оценка профиля знает про тексты; при выключенном флаге — ноль."""
    profile = data_profile(_cfg())
    assert profile["incident_texts"] is True
    assert profile["incident_texts_days"] == 10  # окно обрезано по days
    assert profile["approx_rows"]["incident_texts"] > 0
    assert profile["approx_rows"]["incident_texts"] < profile["events_total"]

    off = data_profile(_cfg(incident_texts=False))
    assert off["approx_rows"]["incident_texts"] == 0


def test_negative_incident_texts_days_is_rejected() -> None:
    """Отрицательная глубина окна — ошибка конфигурации."""
    with pytest.raises(ValueError):
        SyntheticConfig(chats=1, events_per_chat=1, users_per_chat=1, incident_texts_days=-1)
