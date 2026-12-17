"""Child entry point: use production runtimes with loopback-only provider I/O."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import suppress
from functools import partial
from pathlib import Path
from unittest.mock import patch

import aiohttp
import uvicorn
from aiogram.client.telegram import TelegramAPIServer
from yarl import URL

from app.utils.settings import Settings

TG_TOKEN = "10001:e2e-fake-token"
VK_SECRET = "e2e-vk-publisher-only"
VK_POLL_ORIGIN = "https://vk-e2e.invalid"


def loopback_requests(provider: str, panel: str | None):
    """Keep VK's HTTPS discovery validation; redirect only the fake poll URL at I/O."""
    request = aiohttp.ClientSession._request
    origins = {provider, panel}

    async def local(session, method, url, **kwargs):
        url = URL(url)
        if str(url.origin()) == VK_POLL_ORIGIN and url.path.startswith("/vk/poll/"):
            url = URL(provider).join(url.relative())
        if str(url.origin()) not in origins:
            raise AssertionError(f"non-fixture HTTP origin: {url.origin()}")
        kwargs["allow_redirects"] = False
        return await request(session, method, url, **kwargs)

    return patch.object(aiohttp.ClientSession, "_request", local)


async def stop_on_marker(marker: Path, stop: asyncio.Event) -> None:
    while not marker.exists():
        await asyncio.sleep(0.05)
    stop.set()


async def telegram(db: Path, provider: str, chat_id: int, stop: asyncio.Event) -> None:
    from app.bot import build_app

    app = await build_app(Settings(TG_TOKEN, (chat_id,), database_path=db))
    app.bot.session.api = TelegramAPIServer.from_base(f"{provider}/tg")
    app.start_maintenance()
    polling = asyncio.create_task(app.dispatcher.start_polling(
        app.bot, handle_signals=False, handle_as_tasks=False, close_bot_session=False,
    ))
    shutdown = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({polling, shutdown}, return_when=asyncio.FIRST_COMPLETED)
        if polling not in done:
            await app.dispatcher.stop_polling()
        await polling
        if not stop.is_set():
            raise RuntimeError("Telegram polling exited early")
    finally:
        shutdown.cancel()
        with suppress(asyncio.CancelledError):
            await shutdown
        await app.close()


async def vk(db: Path, provider: str, data: dict, stop: asyncio.Event) -> None:
    from app.db.vk_storage.scoped import ChatRef
    from app.services.feed_delivery import FeedPublisher
    from app.vk import runner
    from app.vk.config import VKConfig
    from app.vk.domain.effects import EffectCapabilities
    from app.vk.transport import client

    group, peer, chat, org = data["scope"]
    panel = data.get("panel")
    cfg = VKConfig(
        enabled=True, group_id=group, token=f"e2e-vk-{group}", database_path=db,
        feed_webhook_secret=VK_SECRET if panel else "",
    )
    self_service = data.get("self_service", False)
    policy = runner.RuntimePolicy(peers=frozenset() if self_service else frozenset({peer}),
                                  commands=True, self_service=self_service)
    grants = None if self_service else {
        ChatRef("vk", chat, group, peer, "conversation"): EffectCapabilities(
            delete_for_all=True, feed_actions=frozenset({"delete"}), feed_org_id=org,
        ),
    }
    # The runner has a fixed production publisher origin. Rebase only the origin, not
    # the publisher or auth, so the real webhook reaches the disposable web process.
    def publisher(_origin, *args, **kwargs):
        return FeedPublisher(panel, *args, **kwargs)

    with patch.object(client, "_API_URL", f"{provider}/vk/method/"), patch.object(
        runner, "FeedPublisher", publisher,
    ):
        result = await runner.run_vk(cfg, policy, stop, approved_capabilities=grants)
    if result or not stop.is_set():
        raise RuntimeError(f"VK group {group} exited early: {result}")


async def web(db: Path, data: dict, stop: asyncio.Event) -> None:
    from web.app import create_app
    from web import message_feed

    os.environ["SHIELD_VK_GROUP_ID"] = str(data["scopes"][0][0])
    os.environ["SHIELD_VK_FEED_WEBHOOK_SECRET"] = VK_SECRET
    with patch.object(message_feed, "load_local_config", return_value=None):
        app = create_app(
            db, backend="sqlite", serve_site=False, secure_cookies=False,
            vk_feed_grants={(bot, chat, org): {"delete"} for bot, _, chat, org in data["scopes"]
                            if bot not in data.get("self_service_groups", ())},
        )
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=0, access_log=False, timeout_graceful_shutdown=3,
    ))

    async def publish_address():
        while not server.started:
            await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        ready = Path(data["ready"])
        pending = ready.with_suffix(".tmp")
        pending.write_text(f"http://127.0.0.1:{port}", encoding="ascii")
        pending.replace(ready)
        await stop.wait()
        server.should_exit = True

    watcher = asyncio.create_task(publish_address())
    try:
        await server.serve()
        if not stop.is_set():
            raise RuntimeError("inline web exited early")
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("telegram", "vk", "web"))
    parser.add_argument("db", type=Path)
    parser.add_argument("provider")
    parser.add_argument("stop", type=Path)
    parser.add_argument("data", type=json.loads)
    args = parser.parse_args()
    data = args.data
    stop = asyncio.Event()
    watcher = asyncio.create_task(stop_on_marker(args.stop, stop))
    run = {
        "telegram": partial(telegram, args.db, args.provider, data.get("chat"), stop),
        "vk": partial(vk, args.db, args.provider, data, stop),
        "web": partial(web, args.db, data, stop),
    }[args.role]
    try:
        with loopback_requests(args.provider, data.get("panel")):
            await run()
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


if __name__ == "__main__":
    asyncio.run(main())
