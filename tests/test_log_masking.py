"""Маскирование секретов в JSON-логах (``app/observability/logging.py``).

Аудит R2 (находки H2 и M1): ``msg`` писался как есть, ``exc_info`` — целиком,
а ``path`` вместе с query-строкой. Здесь проверяем ``mask_secrets`` на типовых
утечках (пароли, токены, ``Authorization``/``Cookie``, DSN с паролем), то, что
обычный текст не портится, и что ``JsonFormatter`` прогоняет через маску
``msg``, ``path``/``query`` и ``exc_info``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys

import pytest

from app.observability.logging import (
    MASK,
    JsonFormatter,
    SlowQueryLogger,
    mask_secrets,
)

LOGGER_NAME = "shield.test.log_masking"


def make_record(
    msg: str,
    args: tuple | None = None,
    *,
    extra: dict | None = None,
) -> logging.LogRecord:
    """Собрать ``LogRecord`` так, как это делает ``logger.info(..., extra=...)``."""
    record = logging.LogRecord(LOGGER_NAME, logging.INFO, __file__, 1, msg, args, None)
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return record


def last_record(caplog: pytest.LogCaptureFixture, logger_name: str = LOGGER_NAME):
    """Последняя запись указанного логгера из ``caplog``."""
    records = [record for record in caplog.records if record.name == logger_name]
    assert records, f"нет записей логгера {logger_name}"
    return records[-1]


# --- mask_secrets: пары ключ/значение ---------------------------------------


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("password=hunter2", "hunter2"),
        ("passwd: s3cr3t-value", "s3cr3t-value"),
        ("pwd=p@ssw0rd", "p@ssw0rd"),
        ('{"token": "abc123"}', "abc123"),
        ("/api/me?token=abc123&lang=ru", "abc123"),
        ("api_key=sk-live-1234567890", "sk-live-1234567890"),
        ('"api_key": "sk-live-abcdef"', "sk-live-abcdef"),
        ("session=sess-42", "sess-42"),
        ("session_id=abc-777", "abc-777"),
        ("dsn=postgresql://shield:hunter2@db:5432/x", "hunter2"),
        ("auth=BasicYm9ndXM6Ym9ndXM=", "BasicYm9ndXM6Ym9ndXM="),
        ("access_token=opaque-value-1", "opaque-value-1"),
    ],
)
def test_mask_secrets_hides_value_by_key(text: str, secret: str) -> None:
    masked = mask_secrets(text)
    assert secret not in masked
    assert MASK in masked


def test_mask_secrets_hides_bearer_token() -> None:
    text = "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij"
    masked = mask_secrets(text)

    assert "eyJhbGciOiJIUzI1NiJ9" not in masked
    assert "abcdefghij" not in masked
    assert MASK in masked


def test_mask_secrets_hides_basic_auth() -> None:
    masked = mask_secrets("Authorization: Basic c2hpZWxkOnBAc3M=")

    assert "c2hpZWxkOnBAc3M=" not in masked
    assert MASK in masked


def test_mask_secrets_hides_cookie_value() -> None:
    masked = mask_secrets("Cookie: portal_sid=abc123; Path=/; HttpOnly")

    assert "abc123" not in masked
    assert masked.startswith(f"Cookie: {MASK}")
    assert "HttpOnly" in masked  # хвост заголовка не съеден


def test_mask_secrets_masks_password_in_pg_dsn() -> None:
    masked = mask_secrets("postgresql://shield:p@ss@db:5432/shield_db")

    assert masked == "postgresql://shield:***@db:5432/shield_db"


def test_mask_secrets_hides_long_urlsafe_token() -> None:
    token = "Zx9_" * 12  # 48 url-safe символов после token=
    masked = mask_secrets(f"/reset?token={token}&user=7")

    assert token not in masked
    assert "user=7" in masked


def test_mask_secrets_hides_bare_jwt_like_token() -> None:
    token = (
        "eyJhbGciOiJIUzI1NiJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    masked = mask_secrets(f"пришёл {token} от клиента")

    assert token not in masked
    assert MASK in masked


def test_mask_secrets_hides_all_secrets_in_one_line() -> None:
    text = "login password=hunter2 token=abc123 api_key=sk-9 cookie=sid-7"

    masked = mask_secrets(text)

    for secret in ("hunter2", "abc123", "sk-9", "sid-7"):
        assert secret not in masked
    assert masked.count(MASK) >= 4


# --- mask_secrets: обычный текст не портится --------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "токен истёк",
        "password policy: минимум 12 символов",
        "Пользователь прошёл проверку",
        "GET /api/ready 200 за 12 ms",
        "slow query",
        "update 42 обработан",
        "",
    ],
)
def test_mask_secrets_keeps_plain_text(text: str) -> None:
    assert mask_secrets(text) == text


def test_mask_secrets_is_idempotent() -> None:
    once = mask_secrets("password=hunter2 Authorization: Bearer abc.def.ghi")

    assert mask_secrets(once) == once


# --- JsonFormatter: msg, path/query, exc_info -------------------------------


def test_json_formatter_masks_secret_in_message(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        logging.getLogger(LOGGER_NAME).info("вход password=%s", "hunter2")

    raw = JsonFormatter().format(last_record(caplog))
    payload = json.loads(raw)

    assert "hunter2" not in raw
    assert payload["msg"] == f"вход password={MASK}"


def test_json_formatter_masks_token_in_path_query(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        logging.getLogger(LOGGER_NAME).info(
            "request", extra={"path": "/api/auth/me?token=SECRETVALUE&page=2"}
        )

    raw = JsonFormatter().format(last_record(caplog))
    payload = json.loads(raw)

    assert "SECRETVALUE" not in raw
    assert payload["path"] == "/api/auth/me"
    assert payload["query"] == f"token={MASK}&page=2"


def test_json_formatter_keeps_path_without_query() -> None:
    payload = json.loads(
        JsonFormatter().format(make_record("request", extra={"path": "/api/ready"}))
    )

    assert payload["path"] == "/api/ready"
    assert "query" not in payload


def test_json_formatter_masks_query_extra() -> None:
    payload = json.loads(
        JsonFormatter().format(make_record("request", extra={"query": "token=abc123&page=2"}))
    )

    assert "abc123" not in payload["query"]
    assert "page=2" in payload["query"]


def test_json_formatter_masks_exception_text() -> None:
    try:
        raise RuntimeError("токен отклонён: token=SECRETVALUE")
    except RuntimeError:
        exc_info = sys.exc_info()

    record = logging.LogRecord(
        LOGGER_NAME, logging.ERROR, __file__, 1, "ошибка обработки", None, exc_info
    )
    raw = JsonFormatter().format(record)
    payload = json.loads(raw)

    assert "SECRETVALUE" not in raw
    assert "RuntimeError" in payload["exc_info"]


def test_json_formatter_keeps_regular_fields_unchanged() -> None:
    payload = json.loads(
        JsonFormatter().format(
            make_record(
                "готово, обработано %s сообщений",
                (3,),
                extra={"event": "handled", "user_id": 42, "route": "/api/ready"},
            )
        )
    )

    assert payload["msg"] == "готово, обработано 3 сообщений"
    assert payload["event"] == "handled"
    assert payload["user_id"] == 42
    assert payload["route"] == "/api/ready"
    assert payload["level"] == "INFO"


def test_json_formatter_does_not_swallow_query_hash(caplog: pytest.LogCaptureFixture) -> None:
    sql = "SELECT * FROM portal_accounts WHERE password_hash = 'pbkdf2_sha256$120000$aa$bb'"
    logger = logging.getLogger("app.observability.slow_query")

    with caplog.at_level(logging.WARNING, logger=logger.name):
        SlowQueryLogger(threshold_ms=0.0, logger=logger).log(sql, duration_ms=1.0, rows=2)

    record = last_record(caplog, "app.observability.slow_query")
    raw = JsonFormatter().format(record)
    payload = json.loads(raw)
    expected_hash = hashlib.sha1(sql[:200].encode("utf-8")).hexdigest()

    # SlowQueryLogger по-прежнему пишет хэш, а не SQL, и маска хэш не трогает.
    assert record.event == "slow_query"
    assert payload["msg"] == "slow query"
    assert payload["query_hash"] == expected_hash
    assert "pbkdf2_sha256" not in raw
    assert sql not in raw
