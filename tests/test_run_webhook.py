"""Тесты врезки бота в ingress-сервис: ``scripts/run_webhook.py``.

Проверяем то, что легко сломать при правках: разбор токенов, создание
``App`` строго один раз на бота и передачу апдейта в ``dispatcher.feed_update``.
Сеть, БД и aiogram-транспорт не нужны: реестр приложений подменяется фейком.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_module() -> Any:
    """Загрузить ``scripts/run_webhook.py`` как модуль (каталог не пакет)."""
    name = "run_webhook_under_test"
    if name in sys.modules:
        return sys.modules[name]
    path = ROOT / "scripts" / "run_webhook.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


run_webhook = _load_module()


# --- parse_tokens -----------------------------------------------------------


def test_parse_tokens_empty():
    assert run_webhook.parse_tokens(None) == {}
    assert run_webhook.parse_tokens("") == {}


def test_parse_tokens_single():
    assert run_webhook.parse_tokens("123:AAbbCCdd") == {123: "123:AAbbCCdd"}


def test_parse_tokens_many_with_spaces():
    parsed = run_webhook.parse_tokens(" 1:aaa , 2:bbb ")
    assert parsed == {1: "1:aaa", 2: "2:bbb"}


def test_parse_tokens_keeps_token_intact():
    """Токен содержит ``:`` — значение обязано остаться ровно таким, как в env."""
    parsed = run_webhook.parse_tokens("777:123456:AAH-secret")
    assert parsed[777] == "777:123456:AAH-secret"


@pytest.mark.parametrize("raw", ["abc:token", "0:token", "-5:token", "12:"])
def test_parse_tokens_rejects_bad(raw: str):
    with pytest.raises(ValueError):
        run_webhook.parse_tokens(raw)


def test_parse_tokens_rejects_duplicate_without_showing_secrets():
    with pytest.raises(ValueError, match="повторный токен") as error:
        run_webhook.parse_tokens("1:first-secret,1:second-secret")
    assert "secret" not in str(error.value)


def test_parse_tokens_redacts_malformed_token():
    with pytest.raises(ValueError) as error:
        run_webhook.parse_tokens("secret-malformed-token:secret-suffix")
    assert "secret" not in str(error.value)
    assert error.value.__suppress_context__


# --- validate_runtime_identity: согласованность bots/tokens на старте ---------


def test_runtime_identity_accepts_matching_sets():
    run_webhook.validate_runtime_identity({1: "s1", 2: "s2"}, {1: "1:tok", 2: "2:tok"})


def test_runtime_identity_rejects_missing_token_without_secret():
    raw = "no-secret-value"
    with pytest.raises(run_webhook.ConfigError) as err:
        run_webhook.validate_runtime_identity({1: raw}, {2: "2:topsecret"})
    message = str(err.value)
    assert "без токена: [1]" in message
    assert "токены без бота: [2]" in message
    assert raw not in message
    assert "topsecret" not in message


def test_runtime_identity_rejects_token_for_other_bot_without_secret():
    with pytest.raises(run_webhook.ConfigError) as err:
        run_webhook.validate_runtime_identity({5: "s"}, {5: "6:supersecret"})
    message = str(err.value)
    assert "5" in message and "6" in message
    assert "supersecret" not in message


def test_runtime_identity_uses_single_fallback_token():
    run_webhook.validate_runtime_identity({7: None}, {}, fallback_token="7:tok")


def test_runtime_identity_rejects_foreign_fallback_token():
    with pytest.raises(run_webhook.ConfigError) as err:
        run_webhook.validate_runtime_identity({7: None}, {}, fallback_token="8:topsecret")
    messages = str(err.value)
    assert "8" in messages and "7" in messages
    assert "topsecret" not in messages


def test_runtime_identity_rejects_multiple_bots_with_one_fallback():
    with pytest.raises(run_webhook.ConfigError):
        run_webhook.validate_runtime_identity({1: "a", 2: "b"}, {}, fallback_token="1:tok")


async def test_registry_tokens_rejects_mismatched_key():
    from app.utils.settings import Settings

    registry = run_webhook.AppRegistry(
        settings=Settings(bot_token="1:token", allowed_chat_ids=()),
        tokens={5: "6:topsecret"},
    )
    with pytest.raises(run_webhook.ConfigError) as err:
        _ = registry.tokens
    assert "topsecret" not in str(err.value)


async def test_registry_rejects_app_with_foreign_bot_id(monkeypatch: pytest.MonkeyPatch):
    from app.utils.settings import Settings

    registry = run_webhook.AppRegistry(
        settings=Settings(bot_token="1:token", allowed_chat_ids=()),
        tokens={5: "5:tok"},
    )
    created: list[Any] = []

    async def wrong_build_app(settings: Any) -> Any:
        app = _FakeApp(bot_id=6)
        created.append(app)
        return app

    monkeypatch.setattr("app.bot.build_app", wrong_build_app)
    with pytest.raises(run_webhook.ConfigError) as err:
        await registry.get(5)
    assert "Bot.id=6" in str(err.value)
    assert "tok" not in str(err.value)
    assert registry._apps == {}
    assert created[0].closed is True


async def test_handler_drops_envelope_for_foreign_bot_id():
    """Envelope с чужим bot_id не должен попасть в Dispatcher."""
    app = _FakeApp(bot_id=2)
    handler = run_webhook.make_handler(_RegistryStub({1: app}))
    await handler(_envelope(bot_id=1))
    assert app.dispatcher.updates == []


# --- AppRegistry ------------------------------------------------------------


class _FakeBot:
    def __init__(self, bot_id: int = 1) -> None:
        self.id = bot_id
        self.session = SimpleNamespace(close=_noop)


class _FakeDispatcher:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    async def feed_update(self, bot: Any, update: Any) -> None:
        self.updates.append({"bot": bot, "update": update})


class _FakeApp:
    def __init__(self, bot_id: int = 1) -> None:
        self.bot = _FakeBot(bot_id)
        self.dispatcher = _FakeDispatcher()
        self.maintenance_started = False
        self.closed = False

    def start_maintenance(self) -> None:
        self.maintenance_started = True

    async def close(self) -> None:
        self.closed = True


async def _noop(*_: Any, **__: Any) -> None:
    return None


def _registry_with(monkeypatch: pytest.MonkeyPatch, tokens: dict[int, str]) -> Any:
    """Реестр, у которого ``build_app`` подменён на фейк (без БД и aiogram)."""
    from app.utils.settings import Settings

    registry = run_webhook.AppRegistry(
        settings=Settings(bot_token="1:token", allowed_chat_ids=()),
        tokens=tokens,
    )
    created: list[Any] = []

    async def fake_build_app(settings: Any) -> Any:
        app = _FakeApp(run_webhook.token_bot_id(settings.bot_token))
        app.settings = settings
        created.append(app)
        return app

    monkeypatch.setattr("app.bot.build_app", fake_build_app)
    return registry, created


async def test_registry_builds_app_once_per_bot(monkeypatch: pytest.MonkeyPatch):
    registry, created = _registry_with(monkeypatch, {5: "5:tok"})
    first = await registry.get(5)
    second = await registry.get(5)
    assert first is second
    assert len(created) == 1
    assert first.maintenance_started is True
    # Токен бота подставлен в настройки, остальное — из базовых.
    assert first.settings.bot_token == "5:tok"
    assert first.settings.allowed_chat_ids == ()


async def test_registry_unknown_bot_returns_none(monkeypatch: pytest.MonkeyPatch):
    registry, created = _registry_with(monkeypatch, {5: "5:tok"})
    assert await registry.get(999) is None
    assert created == []


async def test_registry_falls_back_to_bot_token(monkeypatch: pytest.MonkeyPatch):
    """Без явных токенов единственный бот берётся из ``BOT_TOKEN``."""
    registry, created = _registry_with(monkeypatch, {})
    app = await registry.get(1)
    assert app is not None
    assert len(created) == 1
    assert await registry.get(2) is None


async def test_registry_aclose_closes_every_app(monkeypatch: pytest.MonkeyPatch):
    registry, created = _registry_with(monkeypatch, {1: "1:a", 2: "2:b"})
    await registry.get(1)
    await registry.get(2)
    await registry.aclose()
    assert [app.closed for app in created] == [True, True]
    assert registry._apps == {}


# --- make_handler -----------------------------------------------------------


class _RegistryStub:
    def __init__(self, apps: dict[int, Any]) -> None:
        self.apps = apps

    async def get(self, bot_id: int) -> Any:
        return self.apps.get(bot_id)


def _envelope(bot_id: int = 1, update_id: int = 42) -> Any:
    return SimpleNamespace(
        bot_id=bot_id,
        update_id=update_id,
        chat_id=-100,
        payload={
            "update_id": update_id,
            "message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": -100, "type": "supergroup", "title": "чат"},
                "from": {"id": 1, "is_bot": False, "first_name": "Аня"},
                "text": "привет",
            },
        },
    )


async def test_handler_feeds_update_into_dispatcher():
    app = _FakeApp()
    handler = run_webhook.make_handler(_RegistryStub({1: app}))
    await handler(_envelope())
    assert len(app.dispatcher.updates) == 1
    assert app.dispatcher.updates[0]["bot"] is app.bot


async def test_handler_skips_unknown_bot():
    app = _FakeApp()
    handler = run_webhook.make_handler(_RegistryStub({1: app}))
    await handler(_envelope(bot_id=7))
    assert app.dispatcher.updates == []


async def test_handler_swallows_errors():
    """Исключение обработчика не должно рвать воркер шарда."""

    class _Boom(_FakeApp):
        async def _raise(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("boom")

    app = _Boom()
    app.dispatcher.feed_update = app._raise  # type: ignore[method-assign]
    handler = run_webhook.make_handler(_RegistryStub({1: app}))
    await handler(_envelope())  # не бросает


async def test_handler_rejects_broken_payload():
    """Битый payload логируется, но не вылетает наружу."""
    app = _FakeApp()
    handler = run_webhook.make_handler(_RegistryStub({1: app}))
    envelope = _envelope()
    envelope.payload = {"no_update_id": True}
    await handler(envelope)
    assert app.dispatcher.updates == []


# --- build_app --------------------------------------------------------------


def test_build_app_wires_routes(monkeypatch: pytest.MonkeyPatch):
    # Без изоляции env тест зависел бы от машины разработчика: после строгого
    # парсера неизвестный ``SHIELD_STORE`` — это ошибка, а не memory-дедуп.
    monkeypatch.delenv(run_webhook.ENV_STORE, raising=False)
    monkeypatch.delenv(run_webhook.ENV_DSN, raising=False)
    app = run_webhook.build_app({1: "s"}, shards=2, queue_size=10, secure=False)
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/tg/{bot_id}/webhook" in paths
    assert "/healthz" in paths


# --- dedup_backend: строгий общий парсер SHIELD_STORE ------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "memory"),
        ("", "memory"),
        ("   ", "memory"),
        ("sqlite", "memory"),
        ("SQLite", "memory"),
        ("pg", "pg"),
        (" PG ", "pg"),
    ],
)
def test_dedup_backend_follows_strict_store_env(raw: str | None, expected: str):
    env = {} if raw is None else {run_webhook.ENV_STORE: raw}
    assert run_webhook.dedup_backend(env) == expected


@pytest.mark.parametrize("raw", ["mysql", "postgres", "memory", "1"])
def test_dedup_backend_rejects_unknown_store_value(raw: str):
    """Опечатка в ``SHIELD_STORE`` не должна тихо давать memory-дедуп."""
    with pytest.raises(run_webhook.ConfigError) as err:
        run_webhook.dedup_backend({run_webhook.ENV_STORE: raw})
    assert raw in str(err.value)
    assert run_webhook.ENV_STORE in str(err.value)


def test_dedup_backend_reads_process_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(run_webhook.ENV_STORE, " pg ")
    assert run_webhook.dedup_backend() == "pg"
    monkeypatch.setenv(run_webhook.ENV_STORE, "nonsense")
    with pytest.raises(run_webhook.ConfigError):
        run_webhook.dedup_backend()


# --- CLI: ConfigError — код 2 и сообщение, без traceback ----------------------


def test_main_reports_store_config_error_without_traceback(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv(run_webhook.ENV_STORE, "mysql")
    monkeypatch.delenv(run_webhook.ENV_DSN, raising=False)
    code = run_webhook.main(["--bots", "1:secret", "--dry-run"])  # не бросает
    stderr = capsys.readouterr().err
    assert code == 2
    assert "ошибка конфигурации" in stderr
    assert "mysql" in stderr
    assert run_webhook.ENV_STORE in stderr
    assert "Traceback" not in stderr


def test_main_pg_without_dsn_still_exits_2(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv(run_webhook.ENV_STORE, "pg")
    monkeypatch.delenv(run_webhook.ENV_DSN, raising=False)
    code = run_webhook.main(["--bots", "1:secret", "--dry-run"])
    assert code == 2
    assert run_webhook.ENV_DSN in capsys.readouterr().err


def test_main_blank_store_env_runs_on_memory_dedup(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv(run_webhook.ENV_STORE, "   ")
    monkeypatch.delenv(run_webhook.ENV_DSN, raising=False)
    code = run_webhook.main(["--bots", "1:secret", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "дедуп: memory" in out


def test_main_refuses_to_start_with_unwired_pg_bot(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv(run_webhook.ENV_STORE, "pg")
    monkeypatch.setenv(run_webhook.ENV_DSN, "postgresql://unused/test")
    assert run_webhook.main(["--bots", "1:secret"]) == 2
    assert "SQLite открыт не будет" in capsys.readouterr().err


async def test_default_webhook_lifespan_refuses_unwired_pg_bot(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(run_webhook.ENV_STORE, "pg")
    app = run_webhook.build_app({1: "s"}, shards=1, queue_size=1, secure=False, dedup="memory")
    with pytest.raises(run_webhook.ConfigError, match="SHIELD_STORE=pg"):
        async with app.router.lifespan_context(app):
            pytest.fail("Ingress accepted a split backend configuration")


# --- явный dedup override — отдельный домен, не storage backend ---------------


def test_explicit_dedup_override_ignores_store_env(monkeypatch: pytest.MonkeyPatch):
    """``dedup="memory"`` работает даже при ``SHIELD_STORE=pg`` без DSN."""
    monkeypatch.setenv(run_webhook.ENV_STORE, "pg")
    monkeypatch.delenv(run_webhook.ENV_DSN, raising=False)
    app = run_webhook.build_app({1: "s"}, shards=1, queue_size=1, secure=False, dedup="memory")
    assert app.state.dedup_backend == "memory"


def test_explicit_dedup_override_does_not_parse_store_env(
    monkeypatch: pytest.MonkeyPatch,
):
    """Сломанный storage env не мешает явному override (его нормализует build_app)."""
    monkeypatch.setenv(run_webhook.ENV_STORE, "nonsense")
    app = run_webhook.build_app({1: "s"}, shards=1, queue_size=1, secure=False, dedup=" MEMORY ")
    assert app.state.dedup_backend == "memory"


@pytest.mark.parametrize("mode", ["sqlite", "store", "postgresql"])
def test_explicit_dedup_override_rejects_storage_backends(
    monkeypatch: pytest.MonkeyPatch, mode: str
):
    monkeypatch.delenv(run_webhook.ENV_STORE, raising=False)
    monkeypatch.delenv(run_webhook.ENV_DSN, raising=False)
    with pytest.raises(ValueError) as err:
        run_webhook.build_app({1: "s"}, shards=1, queue_size=1, secure=False, dedup=mode)
    assert mode in str(err.value)
