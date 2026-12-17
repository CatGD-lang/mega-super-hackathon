"""The local launcher selects platforms without using live tokens or APIs."""

import asyncio
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import main
from app.utils.settings import ConfigError
from app.vk.runner import check_schema

_migrate = main._migrate


@pytest.fixture
def local(monkeypatch, tmp_path):
    module = ModuleType("config")
    module.DATABASE_PATH = str(tmp_path / "demo.db")
    monkeypatch.setattr(main, "load_local_config", lambda: module)
    monkeypatch.setattr(main, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(main, "validate_bot_backend", Mock())
    monkeypatch.setattr(main, "setup_logging", Mock())
    monkeypatch.setattr(main, "build_app", AsyncMock(return_value=object()))
    monkeypatch.setattr(main, "_migrate", AsyncMock())
    monkeypatch.setattr(main, "_run_telegram", AsyncMock(return_value=0))
    monkeypatch.setattr(main, "run_vk", AsyncMock(return_value=0))
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize(("telegram", "vk"), [(False, False), (True, False), (False, True), (True, True)])
async def test_platform_selection(local, telegram, vk):
    if telegram:
        local.BOT_TOKEN = "123:fixture"
    if vk:
        local.SHIELD_VK_TOKEN = "vk-fixture"
        local.SHIELD_VK_GROUP_ID = 42
        local.SHIELD_VK_COMMANDS = True
        local.SHIELD_VK_CONVERSATION_PEERS = "2000000042"
    if not (telegram or vk):
        with pytest.raises(ConfigError, match="не настроен ни один бот"):
            await main.run(False)
    else:
        assert await main.run(False) == 0
    assert main.build_app.await_count == main._run_telegram.await_count == int(telegram)
    assert main.run_vk.await_count == int(vk)
    assert main._migrate.await_count == int(vk and not telegram)
    if vk:
        config, policy, _ = main.run_vk.await_args.args
        assert str(config.database_path) == local.DATABASE_PATH
        assert policy.commands and policy.peers == {2000000042}
    if telegram:
        settings, = main.build_app.await_args.args
        assert str(settings.database_path) == local.DATABASE_PATH


@pytest.mark.asyncio
async def test_incomplete_vk_does_not_open_database(local):
    local.SHIELD_VK_TOKEN = "vk-fixture"
    with pytest.raises(ConfigError, match="SHIELD_VK_GROUP_ID"):
        await main.run(False)
    main._migrate.assert_not_awaited()
    main.run_vk.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_vk_only_initializes_a_fresh_sqlite(local, monkeypatch):
    local.SHIELD_VK_TOKEN = "vk-fixture"
    local.SHIELD_VK_GROUP_ID = 42
    monkeypatch.setattr(main, "_migrate", _migrate)
    assert await main.run(True) == 0
    await check_schema(Path(local.DATABASE_PATH))
    main.run_vk.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_loads_env_fallback_and_never_starts_bots(local, capsys):
    local.BOT_TOKEN = "123:local-fixture"
    main.os.environ.update(
        BOT_TOKEN="not-a-valid-token", SHIELD_VK_TOKEN="vk-fixture", SHIELD_VK_GROUP_ID="42",
    )
    assert await main.run(True) == 0
    output = capsys.readouterr().out
    assert "Telegram + VK" in output and "fixture" not in output
    main._migrate.assert_awaited_once()
    main.build_app.assert_not_awaited()
    main._run_telegram.assert_not_awaited()
    main.run_vk.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_failed_platform_does_not_stop_the_other(local):
    local.BOT_TOKEN = "123:fixture"
    local.SHIELD_VK_TOKEN = "vk-fixture"
    local.SHIELD_VK_GROUP_ID = 42
    vk_started, telegram_continued = asyncio.Event(), asyncio.Event()

    async def vk(config, policy, stop):
        vk_started.set()
        raise RuntimeError("fixture failure")

    async def telegram(app, stop):
        await vk_started.wait()
        assert not stop.is_set()
        telegram_continued.set()
        return 0

    main.run_vk.side_effect = vk
    main._run_telegram.side_effect = telegram
    assert await asyncio.wait_for(main.run(False), timeout=2) == 1
    assert telegram_continued.is_set()
