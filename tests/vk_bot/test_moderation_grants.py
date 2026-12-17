from unittest.mock import AsyncMock

import pytest

from app.utils.settings import ConfigError
from app.vk.domain.effects import SanctionExecutor
from app.vk.runner import RuntimePolicy
from scripts import run_vk

from .test_runner import PEER, runtime

KEY = "SHIELD_VK_MODERATION_GRANTS"
ENV = {"SHIELD_VK_COMMANDS": "true", "SHIELD_VK_CONVERSATION_PEERS": str(PEER)}


@pytest.mark.parametrize("value", [
    f"{PEER}:0:pin", f"{PEER}:9223372036854775808:kick", f"{PEER + 1}:9:pin",
    f"{PEER}:9:pin+pin", f"{PEER}:9:pin+", f"{PEER}:9:feed_actions", f"{PEER}:9:raid",
    f"{PEER}:9:pin,{PEER}:10:kick",
])
def test_invalid_moderation_grants_fail_closed(value):
    with pytest.raises(ConfigError, match=KEY):
        RuntimePolicy.from_env(ENV | {KEY: value})


async def test_cli_passes_only_explicit_moderation_grants(monkeypatch, tmp_path):
    for key, value in (ENV | {
        "SHIELD_VK_ENABLED": "true", "SHIELD_VK_GROUP_ID": "7", "SHIELD_VK_TOKEN": "fixture",
        "DATABASE_PATH": str(tmp_path / "fixture.db"), KEY: f"{PEER}:9:kick+join_stream+unpin",
    }).items():
        monkeypatch.setenv(key, value)
    run = AsyncMock(return_value=0)
    monkeypatch.setattr(run_vk, "run_vk", run)
    assert await run_vk._main(check_only=True) == 0
    _, policy, _ = run.await_args.args
    assert run.await_args.kwargs == {"check_only": True}

    grants = dict(policy.moderation_grants)
    async with runtime(tmp_path) as (_, workers):
        chat = await workers.store.allocate_chat(PEER, "conversation")
        executor = SanctionExecutor(
            workers.client, workers.store, workers.operations,
            capabilities=lambda ref: grants[ref.native_peer_id],
        )
        assert executor.supports_ban(chat, 9)
        assert executor.supports_pin(chat, 9, unpin=True)
        assert not executor.supports_pin(chat, 9)
        assert not executor.supports_mute(chat, 9)
        assert not executor.supports_ban(chat, 10)
        assert not executor.supports_pin(chat, 10, unpin=True)

    monkeypatch.delenv(KEY)
    assert await run_vk._main(check_only=False) == 0
    assert not run.await_args.args[1].moderation_grants


def test_grants_require_commands_enabled():
    with pytest.raises(ConfigError, match=KEY):
        RuntimePolicy.from_env(ENV | {"SHIELD_VK_COMMANDS": "false", KEY: f"{PEER}:9:pin"})
