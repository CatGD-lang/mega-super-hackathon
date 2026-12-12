"""Тесты ingress-сервиса ``app.transport.api`` на ``TestClient``.

Без сети и без БД: приёмник ``WebhookReceiver`` работает поверх фейкового
роутера шардов и «шпионского» дедупа, поэтому тесты проверяют именно
контракт HTTP-слоя (коды ответов, тела, заголовки, логи).
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.transport.api import (
    SECRET_HEADER,
    STATUS_TO_HTTP,
    create_transport_app,
)
from app.transport.webhook import (
    ACCEPTED,
    DUPLICATE,
    INVALID,
    REJECTED,
    UNAUTHORIZED,
    HandleResult,
    UpdateEnvelope,
    WebhookReceiver,
)

BOT = 4242
SECRET = "s3cr3t-token"
SHARDS = 4


def message_update(update_id: int, chat_id: int = -500) -> dict[str, Any]:
    """Минимальный апдейт с сообщением в чате."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": "group"},
            "from": {"id": 42, "is_bot": False, "first_name": "Тест"},
            "text": "секретный текст сообщения",
        },
    }


class FakeRouter:
    """Роутер шардов-заглушка: тот же интерфейс, что у ``ShardRouter``."""

    def __init__(self, *, accept: bool = True, shard_count: int = SHARDS) -> None:
        self.accept = accept
        self.shard_count = shard_count
        self.submitted: list[UpdateEnvelope] = []

    def shard_index(self, envelope: UpdateEnvelope) -> int:
        """Стабильный шард по чату, иначе по ``update_id``."""
        key = envelope.chat_id if envelope.chat_id is not None else envelope.update_id
        return key % self.shard_count

    async def submit(self, envelope: UpdateEnvelope) -> bool:
        """Принять апдейт в «очередь» либо отказать (backpressure)."""
        if not self.accept:
            return False
        self.submitted.append(envelope)
        return True


class SpyDedup:
    """Дедуп-заглушка: помнит отметки и записывает вызовы ``unmark``."""

    def __init__(self) -> None:
        self.marked: set[tuple[int, int]] = set()
        self.unmarked: list[tuple[int, int]] = []

    async def check_and_mark(
        self,
        bot_id: int,
        update_id: int,
        *,
        ttl: float,
        now: float | None = None,
    ) -> bool:
        """True — апдейт новый; False — уже видели."""
        key = (bot_id, update_id)
        if key in self.marked:
            return False
        self.marked.add(key)
        return True

    async def unmark(self, bot_id: int, update_id: int) -> None:
        """Снять отметку (откат при перегрузке)."""
        self.unmarked.append((bot_id, update_id))
        self.marked.discard((bot_id, update_id))


class StubReceiver:
    """Приёмник, который всегда отвечает заданным ``HandleResult``."""

    def __init__(self, result: HandleResult) -> None:
        self.result = result
        self.calls: list[tuple[int, dict[str, Any], str | None]] = []

    async def handle(
        self,
        bot_id: int,
        payload: dict[str, Any],
        secret_header: str | None,
    ) -> HandleResult:
        """Запомнить вызов и вернуть предзаданный результат."""
        self.calls.append((bot_id, payload, secret_header))
        return self.result


class FakeBundle:
    """Bundle-заглушка для ``/readyz``: ``ping`` возвращает заданный флаг."""

    backend = "fake"

    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok

    async def ping(self) -> bool:
        """«Проверка БД»: успех или деградация."""
        return self.ok


def make_receiver(
    *, accept: bool = True, secret: str | None = SECRET
) -> tuple[WebhookReceiver, FakeRouter, SpyDedup]:
    """Собрать реальный ``WebhookReceiver`` над фейками."""
    router = FakeRouter(accept=accept)
    dedup = SpyDedup()
    return WebhookReceiver(router, dedup, secret=secret), router, dedup


def make_client(receiver: Any = None, **kwargs: Any) -> TestClient:
    """Клиент по приложению с приёмником по умолчанию (реальным)."""
    if receiver is None:
        receiver, _router, _dedup = make_receiver()
    return TestClient(create_transport_app(receiver, **kwargs))


def post_update(
    client: TestClient,
    payload: Any,
    *,
    bot_id: int = BOT,
    secret: str | None = SECRET,
    **kwargs: Any,
) -> Any:
    """POST апдейта с секретом (``None`` — без заголовка)."""
    headers = {SECRET_HEADER: secret} if secret is not None else {}
    return client.post(f"/tg/{bot_id}/webhook", json=payload, headers=headers, **kwargs)


# --- успешные сценарии --------------------------------------------------------


def test_accepted_returns_200_and_shard() -> None:
    client = make_client()
    response = post_update(client, message_update(1))
    assert response.status_code == 200
    assert response.json() == {"status": ACCEPTED, "shard": (-500) % SHARDS}


def test_duplicate_returns_200() -> None:
    client = make_client()
    assert post_update(client, message_update(2)).status_code == 200
    second = post_update(client, message_update(2))
    assert second.status_code == 200
    assert second.json() == {"status": DUPLICATE}


def test_status_to_http_mapping() -> None:
    assert STATUS_TO_HTTP[ACCEPTED] == 200
    assert STATUS_TO_HTTP[DUPLICATE] == 200
    assert STATUS_TO_HTTP[UNAUTHORIZED] == 401
    assert STATUS_TO_HTTP[INVALID] == 400
    assert STATUS_TO_HTTP[REJECTED] == 503


# --- секрет -------------------------------------------------------------------


def test_wrong_secret_returns_401() -> None:
    client = make_client()
    # Значение заголовка обязано быть ASCII, поэтому «неверный» секрет — латиницей.
    response = post_update(client, message_update(3), secret="wrong-secret")
    assert response.status_code == 401
    assert response.json()["status"] == UNAUTHORIZED


def test_missing_secret_header_returns_401() -> None:
    client = make_client()
    response = post_update(client, message_update(4), secret=None)
    assert response.status_code == 401
    assert response.json()["status"] == UNAUTHORIZED


def test_secret_none_dev_mode_accepts_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    receiver, _router, _dedup = make_receiver(secret=None)
    client = make_client(receiver)
    with caplog.at_level(logging.WARNING):
        response = post_update(client, message_update(5), secret=None)
    assert response.status_code == 200
    assert response.json()["status"] == ACCEPTED
    assert "проверка отключена" in caplog.text


# --- невалидные запросы -------------------------------------------------------


def test_broken_json_returns_400() -> None:
    client = make_client()
    response = client.post(
        f"/tg/{BOT}/webhook",
        content=b"{not json",
        headers={SECRET_HEADER: SECRET, "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["status"] == INVALID


def test_json_array_body_returns_400() -> None:
    client = make_client()
    response = post_update(client, [message_update(6)])
    assert response.status_code == 400
    assert response.json()["status"] == INVALID


def test_bot_id_not_int_returns_404() -> None:
    client = make_client()
    response = client.post(
        "/tg/not-a-number/webhook", json=message_update(7), headers={SECRET_HEADER: SECRET}
    )
    assert response.status_code == 404


def test_bot_id_negative_returns_404() -> None:
    client = make_client()
    response = post_update(client, message_update(8), bot_id=-1)
    assert response.status_code == 404


def test_bot_id_zero_returns_404() -> None:
    client = make_client()
    response = post_update(client, message_update(9), bot_id=0)
    assert response.status_code == 404


def test_missing_update_id_returns_400() -> None:
    client = make_client()
    response = post_update(client, {"message": {"chat": {"id": -500}}})
    assert response.status_code == 400
    assert response.json()["status"] == INVALID


# --- перегрузка и размер тела -------------------------------------------------


def test_backpressure_returns_503_and_unmarks_dedup() -> None:
    receiver, router, dedup = make_receiver(accept=False)
    client = make_client(receiver)
    response = post_update(client, message_update(10))
    assert response.status_code == 503
    assert response.json()["status"] == REJECTED
    # Отметка дедупа снята: повторная доставка от Telegram не потеряется.
    assert dedup.unmarked == [(BOT, 10)]
    assert (BOT, 10) not in dedup.marked
    assert router.submitted == []


def test_content_length_over_limit_returns_413() -> None:
    client = make_client(max_body_bytes=10)
    response = client.post(
        f"/tg/{BOT}/webhook",
        content=b"{}",
        headers={SECRET_HEADER: SECRET, "Content-Length": "999999"},
    )
    assert response.status_code == 413


def test_actual_body_over_limit_returns_413() -> None:
    client = make_client(max_body_bytes=32)
    big = '{"update_id": 11, "pad": "' + "x" * 200 + '"}'
    response = client.post(
        f"/tg/{BOT}/webhook",
        content=big.encode("utf-8"),
        headers={SECRET_HEADER: SECRET, "Content-Type": "application/json"},
    )
    assert response.status_code == 413


def test_max_body_bytes_must_be_positive() -> None:
    receiver, _router, _dedup = make_receiver()
    with pytest.raises(ValueError):
        create_transport_app(receiver, max_body_bytes=0)


def test_streamed_body_over_limit_returns_413() -> None:
    """Chunked-тело без ``Content-Length`` тоже упирается в лимит (не копим память)."""
    client = make_client(max_body_bytes=64)

    def chunks() -> Any:
        for _ in range(20):
            yield b"x" * 32

    response = client.post(
        f"/tg/{BOT}/webhook",
        content=chunks(),
        headers={SECRET_HEADER: SECRET, "Content-Type": "application/json"},
    )
    assert response.status_code == 413


# --- healthz / readyz ---------------------------------------------------------


def test_healthz_ok() -> None:
    client = make_client()
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_ok() -> None:
    client = make_client(ready_getter=lambda: FakeBundle(ok=True))
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_readyz_degraded_when_bundle_down() -> None:
    client = make_client(ready_getter=lambda: FakeBundle(ok=False))
    response = client.get("/readyz")
    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["checks"]["database"]["ok"] is False


def test_readyz_never_raises_when_getter_fails() -> None:
    def broken() -> Any:
        raise RuntimeError("бандл не собрался")

    client = make_client(ready_getter=broken)
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"


def test_readyz_supports_async_getter() -> None:
    async def getter() -> FakeBundle:
        return FakeBundle(ok=True)

    client = make_client(ready_getter=getter)
    assert client.get("/readyz").status_code == 200


# --- заголовки, логи, конфигурация -------------------------------------------


def test_security_headers_present() -> None:
    client = make_client()
    response = client.get("/healthz")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    # Non-secure режим: HSTS не ставим, иначе браузер запомнит HTTPS для localhost.
    assert "Strict-Transport-Security" not in response.headers


def test_security_headers_include_hsts_when_secure() -> None:
    client = make_client(secure=True)
    assert "Strict-Transport-Security" in client.get("/healthz").headers


def test_secret_never_appears_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    client = make_client()
    with caplog.at_level(logging.DEBUG):
        post_update(client, message_update(12))
    assert caplog.records, "webhook должен писать строку на апдейт"
    assert SECRET not in caplog.text
    assert "секретный текст сообщения" not in caplog.text
    # При этом мета апдейта в логе есть.
    assert "update_id=12" in caplog.text
    assert "status=accepted" in caplog.text


def test_one_log_line_per_update_with_duration(caplog: pytest.LogCaptureFixture) -> None:
    receiver = StubReceiver(HandleResult(ACCEPTED, shard=2))
    client = make_client(receiver)
    with caplog.at_level(logging.INFO, logger="app.transport.api"):
        response = post_update(client, message_update(13))
    assert response.status_code == 200
    assert response.json() == {"status": ACCEPTED, "shard": 2}
    records = [r for r in caplog.records if r.name == "app.transport.api"]
    assert len(records) == 1
    assert records[0].duration_ms >= 0
    assert receiver.calls[0][0] == BOT
    assert receiver.calls[0][2] == SECRET


def test_custom_path_prefix() -> None:
    client = make_client(path_prefix="/hook")
    response = client.post(
        f"/hook/{BOT}/webhook", json=message_update(14), headers={SECRET_HEADER: SECRET}
    )
    assert response.status_code == 200
    # Старый префикс больше не обслуживается.
    assert post_update(client, message_update(15)).status_code == 404
