"""Генератор синтетических данных для бенчмарка Phylax Chat Manager.

Модуль намеренно изолирован от боевой логики модерации: он только пишет
строки прямо в таблицы (минуя репозитории), чтобы быстро насыпать большое
набор данных с реалистичным распределением вердиктов, правил и времени.

Ключевые свойства:
  * детерминизм: при фиксированном ``seed`` счётчики строк и вердиктов
    совпадают от запуска к запуску;
  * потоковость: строки отдаются пачками (``generate_rows``), поэтому даже
    профиль ``full`` не держит весь набор в памяти;
  * один и тот же генератор обслуживает SQLite и PostgreSQL — различается
    только слой вставки (``populate_sqlite`` / ``populate_pg``).
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

# Путь к справочнику правил берём от корня репозитория (bench/ лежит рядом с app/).
_RULES_PATH: Final = (
    Path(__file__).resolve().parents[1] / "app" / "analysis" / "data" / "rules.json"
)

# Вердикты схемы событий ограничены allow/review/block, поэтому «delete»
# трактуем как block с действием delete: это исход модерации, а не вердикт.
OUTCOME_WEIGHTS: Final[dict[str, int]] = {
    "allow": 70,
    "review": 20,
    "block": 8,
    "delete": 2,
}

# Вес часа суток: рабочие часы (9–18) вероятнее, ночью почти тишина.
_HOUR_WEIGHTS: Final[tuple[int, ...]] = (
    1,
    1,
    1,
    1,
    1,
    2,
    3,
    5,
    8,
    12,
    14,
    14,
    13,
    12,
    13,
    14,
    14,
    13,
    11,
    9,
    7,
    5,
    3,
    2,
)

_MODES: Final[tuple[str, ...]] = ("review", "review", "review", "auto", "auto", "off")
_FIRST_NAMES: Final[tuple[str, ...]] = (
    "Иван",
    "Мария",
    "Алексей",
    "Ольга",
    "Дмитрий",
    "Анна",
    "Сергей",
    "Елена",
    "Павел",
    "Ксения",
)
_LAST_NAMES: Final[tuple[str, ...]] = (
    "Иванов",
    "Петрова",
    "Смирнов",
    "Кузнецова",
    "Попов",
    "Соколова",
    "Лебедев",
    "Новикова",
    "Морозов",
    "Волкова",
)
_REASONS: Final[tuple[str, ...]] = (
    "спам-рассылка",
    "оскорбления",
    "подозрительные ссылки",
    "призыв к переходу в канал",
    "флуд",
    "нарушение правил чата",
)

# Тексты флаговых инцидентов для ``incident_texts`` (портал показывает их в /errors).
# Выбираются детерминированно от (chat_id, message_id), без обращений к RNG,
# чтобы генерация оставалась воспроизводимой и распределение вердиктов не менялось.
_INCIDENT_TEXTS: Final[tuple[str, ...]] = (
    "Срочно! Заходи в наш канал — розыгрыш 5000 ₽ прямо сейчас, только сегодня!",
    "Работа из дома, 2–3 часа в день, от 80 000 ₽. Пиши в личку, места ограничены.",
    "Друзья, кто ещё не подписался? Переходи по ссылке и забери бонус к депозиту.",
    "Ты совсем не умеешь общаться, закрывай рот и не позорься.",
    "Скидка 90% только по этой ссылке: https://example.invalid/promo?ref=shield",
    "Все уже в новом чате, старая группа мертва — переходим по ссылке.",
    "Куплю/продам аккаунты, крипту, данные карт. Гарант, отзывы, всё анонимно.",
    "Помогите, у меня проблема со здоровьем, подскажите, что принимать...",
    "Подписывайтесь на канал, там каждый день бесплатные сигналы и инсайды.",
    "Всем привет! Это не спам, просто посмотрите ссылку, реально работает.",
    "Заблокируйте этого пользователя, он уже третий день рекламирует казино.",
    "Если не переведёшь 3000 ₽, выложу твою переписку в общий чат.",
)


def _incident_text(chat_id: int, message_id: int) -> str:
    """Детерминированный текст инцидента для пары ``(chat_id, message_id)``."""
    return _INCIDENT_TEXTS[(abs(chat_id) + message_id * 31) % len(_INCIDENT_TEXTS)]


def _incident_text_window(cfg: SyntheticConfig) -> int:
    """Глубина хранения текстов в секундах (не больше окна ``days``)."""
    days = cfg.incident_texts_days or cfg.days
    return min(cfg.days, max(0, days)) * 86400


# Запасной справочник, если rules.json недоступен (тесты, урезанный образ).
_FALLBACK_RULES: Final[tuple[tuple[str, str], ...]] = (
    ("recr_invite_link", "RECRUITMENT"),
    ("recr_join_call", "RECRUITMENT"),
    ("recr_job_bait", "RECRUITMENT"),
    ("spam_reklama", "SPAM"),
    ("spam_caps", "SPAM"),
    ("links_phishing", "SCAM"),
    ("links_suspicious", "SUSPICIOUS"),
    ("violence_threat", "VIOLENCE"),
    ("extremism_slogan", "EXTREMISM"),
    ("illegal_drugs", "ILLEGAL_GOODS"),
    ("privacy_doxxing", "PRIVACY"),
    ("selfharm_talk", "SELF_HARM"),
)

# Канонический порядок таблиц и колонок (имена — как в SQLite, эталон схемы).
_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "chats": (
        "chat_id",
        "title",
        "enabled",
        "mode",
        "review_threshold",
        "block_threshold",
        "max_warnings",
        "mute_duration",
        "ban_duration",
        "log_channel_id",
        "first_message_action",
        "edit_policy",
        "limit_action",
        "limit_duration",
        "org_id",
        "added_by",
        "created_at",
        "updated_at",
    ),
    "seen_users": (
        "chat_id",
        "user_id",
        "username",
        "full_name",
        "first_seen",
        "last_seen",
        "joined_at",
    ),
    "events": (
        "chat_id",
        "message_id",
        "user_id",
        "verdict",
        "score",
        "findings_json",
        "action",
        "rule_id",
        "created_at",
    ),
    "warnings": (
        "chat_id",
        "user_id",
        "moderator_id",
        "rule_id",
        "reason",
        "created_at",
        "expires_at",
        "revoked_at",
    ),
    "punishments": (
        "chat_id",
        "user_id",
        "kind",
        "until",
        "source",
        "moderator_id",
        "reason",
        "event_id",
        "created_at",
        "revoked_at",
    ),
    "immunities": ("chat_id", "user_id", "until", "granted_by", "created_at"),
    "staff": ("chat_id", "user_id", "role", "added_by", "created_at"),
    "chat_rules": ("chat_id", "text", "updated_by", "updated_at"),
}

_TABLES: Final[tuple[str, ...]] = tuple(_COLUMNS)


class _TableWriter:
    """Буферизация строк по таблицам с отдачей готовых пачек."""

    def __init__(self, batch: int) -> None:
        self._batch = max(1, int(batch))
        self._buffers: dict[str, list[dict[str, Any]]] = {table: [] for table in _COLUMNS}

    def add(self, table: str, row: dict[str, Any]) -> None:
        self._buffers[table].append(row)

    def add_many(self, table: str, rows: list[dict[str, Any]]) -> None:
        self._buffers[table].extend(rows)

    def drain(self) -> Iterator[tuple[str, tuple[str, ...], list[dict[str, Any]]]]:
        """Отдать все пачки, накопившие полный размер батча."""
        for table in _TABLES:
            buffer = self._buffers[table]
            while len(buffer) >= self._batch:
                chunk = buffer[: self._batch]
                del buffer[: self._batch]
                yield table, _COLUMNS[table], chunk

    def flush(self) -> Iterator[tuple[str, tuple[str, ...], list[dict[str, Any]]]]:
        """Отдать остатки после обхода всех чатов."""
        for table in _TABLES:
            buffer = self._buffers[table]
            if buffer:
                yield table, _COLUMNS[table], buffer
                self._buffers[table] = []


@dataclass(slots=True)
class SyntheticConfig:
    """Параметры генератора. Значения по умолчанию — полный профиль."""

    chats: int = 100_000
    events_per_chat: int = 100
    users_per_chat: int = 500
    seed: int = 42
    days: int = 90
    # Момент «сейчас» (unix-секунды). ``None`` — зафиксировать текущее время
    # один раз за прогон, чтобы все события легли в окно ``days``.
    now: int | None = None
    # Заполнять ли ``incident_texts`` текстами флаговых инцидентов (PG-режим).
    incident_texts: bool = True
    # Глубина хранения текстов (дни). Совпадает с ретеншеном ``/case`` (30 дней);
    # ``0`` — весь сгенерированный диапазон ``days``. Тексты пишутся только для
    # событий review/block в этом окне — таблица не раздувается.
    incident_texts_days: int = 30

    def __post_init__(self) -> None:
        if self.chats < 1:
            raise ValueError("chats должен быть >= 1")
        if self.events_per_chat < 0:
            raise ValueError("events_per_chat должен быть >= 0")
        if self.users_per_chat < 1:
            raise ValueError("users_per_chat должен быть >= 1")
        if self.days < 1:
            raise ValueError("days должен быть >= 1")
        if self.incident_texts_days < 0:
            raise ValueError("incident_texts_days должен быть >= 0")


@dataclass(slots=True)
class PopulateResult:
    """Что реально вставили (для логов и проверок)."""

    inserted: dict[str, int] = field(default_factory=dict)
    verdicts: dict[str, int] = field(default_factory=dict)
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "inserted": dict(self.inserted),
            "verdicts": dict(self.verdicts),
            "elapsed_s": round(self.elapsed_s, 3),
        }


def load_rule_catalog() -> list[tuple[str, str]]:
    """Прочитать пары ``(rule_id, category)`` из ``rules.json`` или запасного списка."""
    try:
        document = json.loads(_RULES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return list(_FALLBACK_RULES)
    raw_rules = document.get("rules", document) if isinstance(document, dict) else document
    catalog: list[tuple[str, str]] = []
    if isinstance(raw_rules, list):
        for rule in raw_rules:
            if isinstance(rule, dict) and rule.get("id") and rule.get("category"):
                catalog.append((str(rule["id"]), str(rule["category"])))
    return catalog or list(_FALLBACK_RULES)


def _pick_weighted(rng: random.Random, weights: dict[str, int]) -> str:
    """Взвешенный выбор ключа."""
    total = sum(weights.values())
    threshold = rng.randrange(total)
    acc = 0
    for key, weight in weights.items():
        acc += weight
        if threshold < acc:
            return key
    return next(reversed(weights))


def _pick_hour(rng: random.Random) -> int:
    total = sum(_HOUR_WEIGHTS)
    threshold = rng.randrange(total)
    acc = 0
    for hour, weight in enumerate(_HOUR_WEIGHTS):
        acc += weight
        if threshold < acc:
            return hour
    return 0


def _random_ts(rng: random.Random, days: int, end_ts: int) -> int:
    """Случайный момент за последние ``days`` суток, чаще в рабочие часы."""
    day_offset = rng.randrange(days)
    day_start = (end_ts // 86400 - day_offset) * 86400
    ts = day_start + _pick_hour(rng) * 3600 + rng.randrange(60) * 60 + rng.randrange(60)
    if ts > end_ts:
        ts = end_ts - rng.randrange(60 * 60)
    return int(ts)


def _make_findings(
    rng: random.Random, catalog: list[tuple[str, str]], outcome: str, score: int
) -> tuple[str | None, str]:
    """Собрать ``findings_json`` и основной rule_id для непустого события."""
    rule_id, category = catalog[rng.randrange(len(catalog))]
    findings = [{"rule_id": rule_id, "category": category, "score": score}]
    # Иногда добавляем второе сработавшее правило — так журнал реалистичнее.
    if rng.random() < 0.35:
        rule_id2, category2 = catalog[rng.randrange(len(catalog))]
        findings.append({"rule_id": rule_id2, "category": category2, "score": max(0, score - 10)})
    return rule_id, json.dumps(findings, ensure_ascii=False)


def _event_row(
    rng: random.Random,
    cfg: SyntheticConfig,
    catalog: list[tuple[str, str]],
    chat_id: int,
    event_index: int,
    user_ids: list[int],
    end_ts: int,
) -> tuple[dict[str, Any], str]:
    """Одна строка events + выбранный исход (для счётчиков вердиктов)."""
    outcome = _pick_weighted(rng, OUTCOME_WEIGHTS)
    created_at = _random_ts(rng, cfg.days, end_ts)
    user_id = user_ids[rng.randrange(len(user_ids))]

    if outcome == "allow":
        verdict, score, action = "allow", rng.randrange(0, 26), "none"
        rule_id, findings_json = None, "[]"
    elif outcome == "review":
        verdict, action = "review", "review"
        score = rng.randrange(30, 70)
        rule_id, findings_json = _make_findings(rng, catalog, outcome, score)
    elif outcome == "block":
        verdict, action = "block", "delete,ban"
        score = rng.randrange(70, 96)
        rule_id, findings_json = _make_findings(rng, catalog, outcome, score)
    else:  # delete — block с действием удаления
        verdict, action = "block", "delete"
        score = rng.randrange(80, 101)
        rule_id, findings_json = _make_findings(rng, catalog, outcome, score)

    row = {
        "chat_id": chat_id,
        "message_id": event_index + 1,
        "user_id": user_id,
        "verdict": verdict,
        "score": score,
        "findings_json": findings_json,
        "action": action,
        "rule_id": rule_id,
        "created_at": created_at,
    }
    # Тексты пишем только для флаговых событий и только в окне хранения:
    # ровно то, что увидел бы портал через LEFT JOIN incident_texts.
    if cfg.incident_texts and verdict in ("review", "block"):
        if created_at >= end_ts - _incident_text_window(cfg):
            row["incident_text"] = _incident_text(chat_id, row["message_id"])
    return row, outcome


def _chat_rows(
    rng: random.Random,
    cfg: SyntheticConfig,
    chat_index: int,
    base_chat_id: int,
    end_ts: int,
) -> tuple[dict[str, Any], int, int]:
    """Строка чата + границы его пользователей и время создания."""
    chat_id = base_chat_id - chat_index
    created_at = end_ts - rng.randrange(cfg.days * 86400)
    mode = _MODES[rng.randrange(len(_MODES))]
    enabled = 1 if rng.random() < 0.9 else 0
    row = {
        "chat_id": chat_id,
        "title": f"Синтетический чат #{chat_index + 1}",
        "enabled": enabled,
        "mode": mode,
        "review_threshold": 30,
        "block_threshold": rng.choice((70, 75, 80)),
        "max_warnings": rng.choice((2, 3, 3, 4)),
        "mute_duration": 3600,
        "ban_duration": 0,
        "log_channel_id": None,
        "first_message_action": "review",
        "edit_policy": "reanalyze",
        "limit_action": rng.choice((None, "mute", "kick")),
        "limit_duration": 0,
        "org_id": None,
        "added_by": None,
        "created_at": created_at,
        "updated_at": created_at,
    }
    return row, chat_index * cfg.users_per_chat, created_at


def _user_rows(
    rng: random.Random, cfg: SyntheticConfig, chat_id: int, user_start: int, end_ts: int
) -> list[dict[str, Any]]:
    """Пользователи одного чата (seen_users)."""
    rows: list[dict[str, Any]] = []
    for j in range(cfg.users_per_chat):
        user_id = 1_000_000 + user_start + j + 1
        first_seen = end_ts - rng.randrange(cfg.days * 86400)
        last_seen = min(end_ts, first_seen + rng.randrange(0, 30 * 86400))
        rows.append(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "username": f"user_{user_start + j + 1}",
                "full_name": (
                    f"{_FIRST_NAMES[rng.randrange(len(_FIRST_NAMES))]} "
                    f"{_LAST_NAMES[rng.randrange(len(_LAST_NAMES))]}"
                ),
                "first_seen": first_seen,
                "last_seen": last_seen,
                "joined_at": first_seen if rng.random() < 0.7 else None,
            }
        )
    return rows


def _aux_rows(
    rng: random.Random,
    cfg: SyntheticConfig,
    chat_id: int,
    user_ids: list[int],
    catalog: list[tuple[str, str]],
    end_ts: int,
) -> dict[str, list[dict[str, Any]]]:
    """Умеренные варны/наказания/иммунитеты/штат/правила по одному чату."""
    out: dict[str, list[dict[str, Any]]] = {
        "warnings": [],
        "punishments": [],
        "immunities": [],
        "staff": [],
        "chat_rules": [],
    }
    # Варны: примерно 8% от числа событий, но не больше числа пользователей.
    n_warnings = min(len(user_ids), int(cfg.events_per_chat * 0.08) + rng.randrange(0, 2))
    for _ in range(n_warnings):
        created = _random_ts(rng, cfg.days, end_ts)
        revoked = created + rng.randrange(3600, 7 * 86400) if rng.random() < 0.2 else None
        rule_id = catalog[rng.randrange(len(catalog))][0] if catalog else None
        out["warnings"].append(
            {
                "chat_id": chat_id,
                "user_id": user_ids[rng.randrange(len(user_ids))],
                "moderator_id": None,
                "rule_id": rule_id,
                "reason": _REASONS[rng.randrange(len(_REASONS))],
                "created_at": created,
                "expires_at": created + 30 * 86400,
                "revoked_at": revoked,
            }
        )
    # Наказания: около 4% событий.
    n_punish = int(cfg.events_per_chat * 0.04) + rng.randrange(0, 2)
    for _ in range(n_punish):
        created = _random_ts(rng, cfg.days, end_ts)
        kind = rng.choice(("mute", "mute", "ban", "kick", "warn"))
        until = created + 86400 if kind in ("mute", "ban") and rng.random() < 0.8 else None
        revoked = created + rng.randrange(3600, 3 * 86400) if rng.random() < 0.15 else None
        out["punishments"].append(
            {
                "chat_id": chat_id,
                "user_id": user_ids[rng.randrange(len(user_ids))],
                "kind": kind,
                "until": until,
                "source": "auto" if rng.random() < 0.7 else "manual",
                "moderator_id": None,
                "reason": _REASONS[rng.randrange(len(_REASONS))],
                "event_id": None,
                "created_at": created,
                "revoked_at": revoked,
            }
        )
    # Иммунитеты: 0–2 на чат (уникальные пользователи — PK chat_id,user_id).
    for user_id in rng.sample(user_ids, min(len(user_ids), rng.randrange(0, 3))):
        created = _random_ts(rng, cfg.days, end_ts)
        out["immunities"].append(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "until": created + 7 * 86400,
                "granted_by": None,
                "created_at": created,
            }
        )
    # Штат: 0–4 человека, роли moderator/auditor (уникальные — PK chat_id,user_id).
    for user_id in rng.sample(user_ids, min(len(user_ids), rng.randrange(0, 5))):
        out["staff"].append(
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "role": "moderator" if rng.random() < 0.7 else "auditor",
                "added_by": None,
                "created_at": end_ts - rng.randrange(cfg.days * 86400),
            }
        )
    # Правила чата: примерно у половины чатов.
    if rng.random() < 0.5:
        out["chat_rules"].append(
            {
                "chat_id": chat_id,
                "text": "Уважайте участников. Реклама и переходы в каналы запрещены.",
                "updated_by": None,
                "updated_at": end_ts - rng.randrange(cfg.days * 86400),
            }
        )
    return out


def generate_rows(
    cfg: SyntheticConfig, *, batch: int = 1000
) -> Iterator[tuple[str, tuple[str, ...], list[dict[str, Any]]]]:
    """Детерминированно отдавать пачки строк ``(table, columns, rows)``.

    Единый ``random.Random(seed)`` на весь обход гарантирует, что счётчики
    строк и распределение вердиктов не зависят от окружения.
    """
    rng = random.Random(cfg.seed)
    end_ts = int(cfg.now) if cfg.now is not None else int(time.time())
    catalog = load_rule_catalog()
    base_chat_id = -1_000_000_000_000  # Telegram-диапазон супергрупп: -100…
    writer = _TableWriter(batch)
    verdict_counts: dict[str, int] = {key: 0 for key in OUTCOME_WEIGHTS}

    for chat_index in range(cfg.chats):
        chat_row, user_start, _created_at = _chat_rows(rng, cfg, chat_index, base_chat_id, end_ts)
        chat_id = chat_row["chat_id"]
        writer.add("chats", chat_row)
        user_rows = _user_rows(rng, cfg, chat_id, user_start, end_ts)
        writer.add_many("seen_users", user_rows)
        user_ids = [row["user_id"] for row in user_rows]

        for event_index in range(cfg.events_per_chat):
            event_row, outcome = _event_row(
                rng, cfg, catalog, chat_id, event_index, user_ids, end_ts
            )
            writer.add("events", event_row)
            verdict_counts[outcome] += 1

        aux = _aux_rows(rng, cfg, chat_id, user_ids, catalog, end_ts)
        for table, rows in aux.items():
            writer.add_many(table, rows)

        yield from writer.drain()

    yield from writer.flush()


def data_profile(cfg: SyntheticConfig) -> dict[str, Any]:
    """Описание того, что будет сгенерировано (для логов/отчёта), без записи в БД."""
    total_events = cfg.chats * cfg.events_per_chat
    total_users = cfg.chats * cfg.users_per_chat
    total_weight = sum(OUTCOME_WEIGHTS.values())
    expected = {
        key: total_events * weight // total_weight for key, weight in OUTCOME_WEIGHTS.items()
    }
    # Приблизительные объёмы вспомогательных таблиц (по средним из _aux_rows).
    approx_warnings = cfg.chats * int(cfg.events_per_chat * 0.08 + 1)
    approx_punish = cfg.chats * int(cfg.events_per_chat * 0.04 + 1)
    approx_immunities = cfg.chats
    approx_staff = cfg.chats * 2
    approx_rules = cfg.chats // 2
    # Тексты: флаговые события (review/block/delete), только в окне хранения.
    flagged_weight = (
        OUTCOME_WEIGHTS["review"] + OUTCOME_WEIGHTS["block"] + OUTCOME_WEIGHTS["delete"]
    )
    window_days = min(cfg.days, cfg.incident_texts_days or cfg.days)
    approx_incident_texts = (
        int(total_events * flagged_weight / total_weight * window_days / cfg.days)
        if cfg.incident_texts
        else 0
    )
    return {
        "chats": cfg.chats,
        "events_per_chat": cfg.events_per_chat,
        "users_per_chat": cfg.users_per_chat,
        "days": cfg.days,
        "seed": cfg.seed,
        "events_total": total_events,
        "users_total": total_users,
        "verdict_weights": dict(OUTCOME_WEIGHTS),
        "expected_outcomes": expected,
        "incident_texts": cfg.incident_texts,
        "incident_texts_days": window_days,
        "approx_rows": {
            "chats": cfg.chats,
            "seen_users": total_users,
            "events": total_events,
            "warnings": approx_warnings,
            "punishments": approx_punish,
            "immunities": approx_immunities,
            "staff": approx_staff,
            "chat_rules": approx_rules,
            "incident_texts": approx_incident_texts,
        },
        "approx_total_rows": (
            cfg.chats
            + total_users
            + total_events
            + approx_warnings
            + approx_punish
            + approx_immunities
            + approx_staff
            + approx_rules
            + approx_incident_texts
        ),
    }


def _insert_sql(table: str, columns: tuple[str, ...]) -> str:
    placeholders = ", ".join("?" for _ in columns)
    column_list = ", ".join(columns)
    return f"INSERT INTO {table} ({column_list}) VALUES ({placeholders})"


def _rows_as_tuples(columns: tuple[str, ...], rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [tuple(row[column] for column in columns) for row in rows]


async def populate_sqlite(
    conn: Any,
    cfg: SyntheticConfig,
    *,
    batch: int = 1000,
    progress: Callable[[str, int], None] | None = None,
) -> PopulateResult:
    """Насыпать данные в SQLite прямыми INSERT пачками (не через репозитории).

    Схема должна уже существовать (``app.db.database.init_db``). Включаем
    WAL и ``synchronous=NORMAL`` — это в разы ускоряет массовую запись и не
    влияет на корректность бенчмарка чтений.
    """
    result = PopulateResult()
    started = time.perf_counter()
    await conn.execute("PRAGMA journal_mode = WAL")
    await conn.execute("PRAGMA synchronous = NORMAL")
    await conn.commit()

    totals: dict[str, int] = {table: 0 for table in _TABLES}
    verdicts: dict[str, int] = {}
    for table, columns, rows in generate_rows(cfg, batch=batch):
        sql = _insert_sql(table, columns)
        await conn.executemany(sql, _rows_as_tuples(columns, rows))
        await conn.commit()  # одна транзакция на батч
        totals[table] += len(rows)
        if table == "events":
            for row in rows:
                verdict = row["verdict"]
                verdicts[verdict] = verdicts.get(verdict, 0) + 1
        if progress is not None:
            progress(table, totals[table])

    result.inserted = totals
    result.verdicts = verdicts
    result.elapsed_s = time.perf_counter() - started
    return result


# --- PostgreSQL -------------------------------------------------------------

# PG-схема отличается мелочами: события хранят findings как JSONB, у warnings
# и punishments есть денормализованный org_id. Приводим строки генератора к
# этим колонкам отдельным адаптером.
_PG_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "chats": _COLUMNS["chats"],
    "seen_users": _COLUMNS["seen_users"],
    "events": (
        "chat_id",
        "org_id",
        "message_id",
        "user_id",
        "verdict",
        "score",
        "findings",
        "action",
        "rule_id",
        "created_at",
    ),
    "warnings": (
        "chat_id",
        "org_id",
        "user_id",
        "moderator_id",
        "rule_id",
        "reason",
        "created_at",
        "expires_at",
        "revoked_at",
    ),
    "punishments": (
        "chat_id",
        "org_id",
        "user_id",
        "kind",
        "until",
        "source",
        "moderator_id",
        "reason",
        "event_id",
        "created_at",
        "revoked_at",
    ),
    "immunities": _COLUMNS["immunities"],
    "staff": _COLUMNS["staff"],
    "chat_rules": _COLUMNS["chat_rules"],
}


def _pg_insert_sql(table: str, columns: tuple[str, ...]) -> str:
    placeholders = ", ".join(f"${index}" for index in range(1, len(columns) + 1))
    column_list = ", ".join(columns)
    return f"INSERT INTO {table} ({column_list}) VALUES ({placeholders})"


def _pg_rows(table: str, rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    columns = _PG_COLUMNS[table]
    out: list[tuple[Any, ...]] = []
    for row in rows:
        values: list[Any] = []
        for column in columns:
            if column == "org_id":
                values.append(None)
            elif column == "findings":
                # findings_json -> JSONB (asyncpg ждёт строку/объект под $n::jsonb).
                values.append(row["findings_json"])
            elif column == "enabled":
                values.append(bool(row["enabled"]))
            else:
                values.append(row[column])
        out.append(tuple(values))
    return out


# Тексты инцидентов ищем JOIN-ом по (chat_id, message_id): ``events.id`` — identity,
# заранее неизвестен, а пара в сгенерированном наборе уникальна.
_INCIDENT_TEXTS_INSERT: Final = """
INSERT INTO incident_texts (event_id, chat_id, text, created_at)
SELECT e.id, e.chat_id, v.text, e.created_at
FROM unnest($1::bigint[], $2::bigint[], $3::text[]) AS v(chat_id, message_id, text)
JOIN events e ON e.chat_id = v.chat_id AND e.message_id = v.message_id
ON CONFLICT (event_id) DO NOTHING
"""


def _event_texts(
    rows: list[dict[str, Any]],
) -> tuple[list[int], list[int], list[str]]:
    """Разложить тексты пачки событий в три параллельных массива для ``unnest``."""
    chat_ids: list[int] = []
    message_ids: list[int] = []
    texts: list[str] = []
    for row in rows:
        text = row.get("incident_text")
        if text:
            chat_ids.append(int(row["chat_id"]))
            message_ids.append(int(row["message_id"]))
            texts.append(str(text))
    return chat_ids, message_ids, texts


def _rowcount(status: Any) -> int | None:
    """Число строк из статуса PG (``INSERT 0 42``); ``None`` — статус не разобрали."""
    if not isinstance(status, str):
        return None
    try:
        return int(status.rstrip().rsplit(" ", 1)[-1])
    except ValueError:
        return None


async def insert_incident_texts(conn: Any, rows: list[dict[str, Any]]) -> int:
    """Записать тексты пачки событий в ``incident_texts`` одним запросом.

    Возвращает фактически вставленное число строк (под ``ON CONFLICT DO NOTHING``
    повторная генерация не двоит тексты).
    """
    chat_ids, message_ids, texts = _event_texts(rows)
    if not texts:
        return 0
    status = await conn.execute(_INCIDENT_TEXTS_INSERT, chat_ids, message_ids, texts)
    count = _rowcount(status)
    return len(texts) if count is None else count


async def populate_pg(
    conn: Any,
    cfg: SyntheticConfig,
    *,
    batch: int = 1000,
    progress: Callable[[str, int], None] | None = None,
) -> PopulateResult:
    """Насыпать данные в PostgreSQL через asyncpg (``executemany``).

    Схема берётся из ``db/pg/schema.sql`` (применяет A1/``migrate.py``). JSONB
    передаём строкой с явным кастом ``::jsonb``; булевы — настоящими bool.
    ``COPY`` быстрее, но ``executemany`` проще и достаточно для профилей
    smoke/small; для ``full`` см. README.

    После каждой пачки ``events`` пишем тексты флаговых событий в
    ``incident_texts`` (``cfg.incident_texts``), чтобы портал/бенч не получал
    пустые ``text`` из-за незаполненной таблицы.
    """
    result = PopulateResult()
    started = time.perf_counter()
    totals: dict[str, int] = {table: 0 for table in _PG_COLUMNS}
    totals["incident_texts"] = 0
    verdicts: dict[str, int] = {}

    for table, _columns, rows in generate_rows(cfg, batch=batch):
        if table not in _PG_COLUMNS:
            continue
        pg_columns = _PG_COLUMNS[table]
        sql = _pg_insert_sql(table, pg_columns)
        if "findings" in pg_columns:
            # Явный каст последнего JSONB-параметра.
            sql = sql.replace(
                f"${pg_columns.index('findings') + 1}",
                f"${pg_columns.index('findings') + 1}::jsonb",
            )
        await conn.executemany(sql, _pg_rows(table, rows))
        totals[table] += len(rows)
        if table == "events":
            for row in rows:
                verdict = row["verdict"]
                verdicts[verdict] = verdicts.get(verdict, 0) + 1
            # Тексты инцидентов — сразу после пачки событий, чтобы JOIN нашёл их id.
            totals["incident_texts"] += await insert_incident_texts(conn, rows)
            if progress is not None:
                progress("incident_texts", totals["incident_texts"])
        if progress is not None:
            progress(table, totals[table])

    result.inserted = totals
    result.verdicts = verdicts
    result.elapsed_s = time.perf_counter() - started
    return result


__all__ = [
    "OUTCOME_WEIGHTS",
    "PopulateResult",
    "SyntheticConfig",
    "data_profile",
    "generate_rows",
    "insert_incident_texts",
    "load_rule_catalog",
    "populate_pg",
    "populate_sqlite",
]
