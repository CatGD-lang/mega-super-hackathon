from __future__ import annotations

import asyncio
import socket
import sqlite3
from contextlib import closing
from dataclasses import replace

import aiohttp
import pytest
from multidict import CIMultiDict
from yarl import URL

from app.services.feed_policy import RETENTION_SECONDS
from app.vk.domain import media
from app.vk.domain.media import MediaWorker
from app.vk.transport.events import MediaRef

from .test_runner import PEER, ingest, message, runtime

HOST = "cdn.example.test"
CDN = f"https://{HOST}/photo.jpg?signature=test"
JPEG = b"\xff\xd8\xffimage\xff\xd9"
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
    "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
)
PHOTO = MediaRef("photo", -7, 42)


def sql(path, statement, params=()):
    with closing(sqlite3.connect(path)) as conn, conn:
        return conn.execute(statement, params).fetchall()


def saved(path):
    return sql(path, "SELECT platform, org_id, message_id, media, media_type, media_extension "
               "FROM message_feed ORDER BY platform, message_id")


def response(*, url=CDN, **changes):
    return {"count": 1, "items": [{
        "peer_id": PEER, "date": 100, "conversation_message_id": 5, "from_id": 15, "id": 192,
        "attachments": [{"type": "photo", "photo": {"owner_id": -7, "id": 42, "sizes": [
            {"width": 100, "height": 200, "url": url},
            {"width": 10000, "height": 10000, "url": f"https://{HOST}/oversize.jpg"},
            {"width": 400, "height": 400, "url": "https://bad.example.test/large.jpg"},
        ]}}], **changes,
    }]}


async def setup(path, workers):
    chat = await workers.store.allocate_chat(PEER, "conversation")
    sql(path, "INSERT INTO portal_orgs(id, name, created_at, owner_telegram_id, owner_platform) "
        "VALUES (9, 'original', 1, 18, 'vk'), (10, 'another', 1, 19, 'vk')")
    sql(path, "UPDATE chats SET org_id=9 WHERE chat_id=?", (chat.chat_id,))
    sql(path, "INSERT INTO message_feed_groups(chat_id, platform) VALUES (?, 'vk')",
        (chat.chat_id,))
    sql(path, "INSERT INTO message_feed(platform, chat_id, message_id, org_id, created_at) "
        "VALUES ('telegram', -100, 5, 9, 100)")
    claim = await ingest(workers, message(
        media_refs=(MediaRef("link", url=f"https://{HOST}/user-supplied"), PHOTO),
    ))
    notice = await workers.feed.capture(chat, claim)
    assert notice is not None
    return chat, claim, notice


def worker(path, workers, **changes):
    options = dict(bot_id=7, peers=frozenset({PEER}), cdn_hosts=frozenset({HOST}),
                   clock=workers.clock)
    return MediaWorker(path, workers.client, **(options | changes))


async def test_avatar_download_uses_exact_host_and_tighter_budget(tmp_path, monkeypatch):
    from app.services.profile_avatar import MAX_AVATAR_BYTES

    async with runtime(tmp_path) as (path, workers):
        service = worker(path, workers)
        seen = []

        async def download(url, limit):
            seen.append((str(url), limit))
            return bytearray(JPEG), "image/jpeg"

        monkeypatch.setattr(service, "_download_image", download)
        assert await service.download_avatar("https://other.example.test/a.jpg") is None
        assert await service.download_avatar(CDN) == ("image/jpeg", JPEG)
        await service.close()
        assert await service.download_avatar(CDN) is None
        assert seen == [(CDN, MAX_AVATAR_BYTES)]


async def test_exact_lookup_and_blob_commit_before_scoped_notice(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        args = await setup(path, workers)
        workers.client.answer = response()
        notices = []

        class Publisher:
            def publish(self, *scope):
                # Another connection must already see the committed bytes.
                assert saved(path) == [
                    ("telegram", 9, 5, None, None, None), ("vk", 9, 5, JPEG, "image/jpeg", "jpg"),
                ]
                notices.append(scope)

        service = worker(path, workers, publisher=Publisher())
        urls = []

        async def download(url):
            urls.append(str(url))
            return bytearray(JPEG), "image/jpeg"

        monkeypatch.setattr(service, "_download", download)
        assert service.schedule(*args)
        assert not service.schedule(*args)  # Duplicate in flight.
        await service.wait_idle()
        assert service.schedule(*args)
        await service.wait_idle()  # A persisted blob blocks even a later retry.
        await service.close()
        assert not service.schedule(*args)
        assert notices == [(args[0].chat_id, 9, 5, 0)]
        assert urls == [CDN]
        assert workers.client.calls == [("messages.getByConversationMessageId", {
            "peer_id": PEER, "conversation_message_ids": [5],
        })]


async def test_disabled_and_foreign_scope_never_query_vk(tmp_path):
    async with runtime(tmp_path) as (path, workers):
        chat, claim, notice = await setup(path, workers)
        assert not MediaWorker(
            path, workers.client, bot_id=7, peers=frozenset({PEER}),
        ).schedule(chat, claim, notice)
        service = worker(path, workers)
        assert not service.schedule(chat, replace(claim, group_id=8), notice)
        assert not service.schedule(chat, claim, replace(notice, message_id=6))
        assert not service.schedule(chat, claim, replace(notice, chat_id=chat.chat_id - 1))
        assert not service.schedule(chat, replace(claim, event=message(
            media_refs=(MediaRef("link", url=CDN),),
        )), notice)
        assert service.schedule(chat, claim, replace(notice, org_id=10))
        await service.wait_idle()
        assert workers.client.calls == []


@pytest.mark.parametrize("payload", [
    response(peer_id=PEER + 1), response(conversation_message_id=6), response(from_id=16),
    response(id=193), response(date=101), response(action={}), {"count": True, "items": []},
    {"count": 1, "items": response()["items"] * 2},
    response(attachments=[{"type": "link", "link": {"url": CDN}}]),
    response(attachments=[], reply_message=response()["items"][0]),
    response(attachments=[{"type": "photo", "photo": {"owner_id": -7, "id": 43, "sizes": [
        {"width": 100, "height": 100, "url": CDN},
    ]}}]),
])
async def test_api_response_must_attest_original_photo(tmp_path, monkeypatch, payload):
    async with runtime(tmp_path) as (path, workers):
        args = await setup(path, workers)
        workers.client.answer = payload
        service = worker(path, workers)

        async def forbidden(_):
            pytest.fail("must not call the CDN for an unverified attachment")

        monkeypatch.setattr(service, "_download", forbidden)
        assert service.schedule(*args)
        await service.wait_idle()
        assert len(workers.client.calls) == 1
        assert saved(path)[1][3:] == (None, None, None)


@pytest.mark.parametrize("phase", ["during_api", "during_download"])
@pytest.mark.parametrize("change", [
    "UPDATE chats SET org_id=10 WHERE platform='vk'",
    "UPDATE chats SET bot_id=8 WHERE platform='vk'",
    "UPDATE chats SET enabled=0 WHERE platform='vk'",
    "UPDATE chats SET native_peer_id=native_peer_id+1 WHERE platform='vk'",
    "DELETE FROM message_feed_groups WHERE platform='vk'",
    "DELETE FROM message_feed WHERE platform='vk'",
    "UPDATE message_feed SET native_message_id=193 WHERE platform='vk'",
    "UPDATE message_feed SET org_id=10 WHERE platform='vk'",
    "ttl",
])
async def test_scope_and_retention_are_rechecked_without_holding_db_lock(
    tmp_path, monkeypatch, phase, change,
):
    async with runtime(tmp_path) as (path, workers):
        args = await setup(path, workers)
        downloads = []

        def mutate():
            if change == "ttl":
                workers.clock.now += RETENTION_SECONDS
            else:
                sql(path, change)

        async def call(*_):
            if phase == "during_api":
                mutate()
            return response()

        async def download(url):
            downloads.append(url)
            mutate()
            return bytearray(JPEG), "image/jpeg"

        class Publisher:
            def publish(self, *_):
                pytest.fail("a stale job may not publish")

        monkeypatch.setattr(workers.client, "call", call)
        service = worker(path, workers, publisher=Publisher())
        monkeypatch.setattr(service, "_download", download)
        assert service.schedule(*args)
        await service.wait_idle()
        assert len(downloads) == (phase == "during_download")
        assert all(record[3:] == (None, None, None) for record in saved(path))


async def test_concurrency_queue_bounds_and_timeout(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        chat, claim, notice = await setup(path, workers)
        entered = asyncio.Event()
        cancelled = []

        async def call(_, params):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.append(params["conversation_message_ids"])

        monkeypatch.setattr(workers.client, "call", call)
        service = worker(path, workers, concurrency=1, max_pending=2, timeout=1)
        assert service.schedule(chat, claim, notice)
        await asyncio.wait_for(entered.wait(), 2)
        for mid in (6, 7):
            new_claim = replace(claim, event=replace(claim.event, cmid=mid))
            assert service.schedule(chat, new_claim, replace(notice, message_id=mid)) == (mid == 6)
        # Closing drains the active bounded job; queued jobs are dropped.
        await asyncio.wait_for(service.close(), 3)
        assert cancelled == [[5]]


async def test_queued_valid_original_waits_for_active_download(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (path, workers):
        chat, claim, notice = await setup(path, workers)
        other_event = replace(claim.event, cmid=6, global_id=193)
        assert await workers.inbox.finish(claim)
        other_claim = await ingest(workers, other_event, "another")
        assert other_claim is not None
        other_notice = await workers.feed.capture(chat, other_claim)
        assert other_notice is not None
        service = worker(path, workers, concurrency=1, max_pending=2)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def call(_, params):
            mid, = params["conversation_message_ids"]
            calls.append(mid)
            return response(conversation_message_id=mid, id=192 + (mid - 5))

        async def download(_):
            started.set()
            await release.wait()
            return bytearray(JPEG), "image/jpeg"

        monkeypatch.setattr(workers.client, "call", call)
        monkeypatch.setattr(service, "_download", download)
        assert service.schedule(chat, claim, notice)
        await asyncio.wait_for(started.wait(), 2)
        assert service.schedule(chat, other_claim, other_notice)
        # Give the queued job its event-loop turn: the provider must not see it yet.
        await asyncio.sleep(0)
        assert calls == [5]
        release.set()
        await service.wait_idle()
        assert calls == [5, 6]
        assert [row[3] for row in saved(path)] == [None, JPEG, JPEG]


@pytest.mark.parametrize("host", ["*.vk.ru", "vk.ru.", "https://vk.ru", "vk.ru:443", "127.0.0.1"])
def test_invalid_config_wildcard_or_non_hostname(tmp_path, host):
    with pytest.raises(ValueError, match="Invalid verified VK CDN hostname"):
        MediaWorker(tmp_path / "unused.db", None, bot_id=7, peers=frozenset({PEER}),
                    cdn_hosts=frozenset({host}))


@pytest.mark.parametrize("url", [
    "http://cdn.example.test/a", "https://cdn.example.test:444/a",
    "https://evil.cdn.example.test/a", "https://cdn.example.test.evil.test/a",
    "https://cdn.example.test./a", "https://cdn.example.test@evil.test/a",
    "https://evil.test@cdn.example.test/a", "https://cdn.example.test\\@evil.test/a",
    "https://cdn.example.test/a#fragment", "https://cdn.example.test/a b",
    "https://cdn.example.test/a?%61ccess_token=sensitive", "https://127.0.0.1/a",
])
def test_cdn_exact_https_allowlist(url):
    assert media._cdn_url(url, frozenset({HOST})) is None
    assert media._cdn_url(CDN, frozenset({HOST})) == URL(CDN, encoded=True)


def dns_answer(ip):
    if ":" in ip:
        return socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443, 0, 0)
    return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443)


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1", "224.0.0.1", "::1",
    "::ffff:8.8.8.8", "fc00::1", "fe80::1", "2002:7f00:1::1", "64:ff9b::7f00:1",
])
async def test_dns_refuses_mixed_public_and_nonpublic_addresses(monkeypatch, address):
    async def resolve(*args, **kwargs):
        return [dns_answer("8.8.8.8"), dns_answer(address)]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(OSError, match="DNS answer refused"):
        await media._PublicResolver(frozenset({HOST}), 1).resolve(HOST, 443)


async def test_timed_out_dns_keeps_its_slot_until_system_call_finishes(monkeypatch):
    release, started = asyncio.Event(), asyncio.Event()

    async def resolve(*_args, **_kwargs):
        started.set()
        await release.wait()
        return [dns_answer("8.8.8.8")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    resolver = media._PublicResolver(frozenset({HOST}), 1)
    request = asyncio.create_task(resolver.resolve(HOST, 443))
    await started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    with pytest.raises(OSError, match="resolution refused"):
        await resolver.resolve(HOST, 443)
    release.set()
    await asyncio.wait(tuple(resolver._pending))
    assert (await resolver.resolve(HOST, 443))[0]["host"] == "8.8.8.8"


async def test_real_connector_dials_only_validated_numeric_addresses(tmp_path, monkeypatch):
    queries, dials = [], []

    async def resolve(host, port, **_):
        queries.append((host, port))
        return [dns_answer("8.8.8.8"), dns_answer("2606:4700::1111")]

    async def dial(*, addr_infos, **_):
        dials.extend(addr_infos)
        raise OSError("offline test")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", dial)
    service = MediaWorker(tmp_path / "unused.db", None, bot_id=7, peers=frozenset({PEER}),
                          cdn_hosts=frozenset({HOST}))
    with pytest.raises(aiohttp.ClientConnectorError):
        await service._download(URL(CDN))
    assert queries == [(HOST + ".", 443)]
    assert {info[-1] for info in dials} == {("8.8.8.8", 443), ("2606:4700::1111", 443, 0, 0)}


@pytest.mark.parametrize("status, mime, length, headers, chunks, result", [
    (200, "image/jpeg", len(JPEG), {}, [JPEG[:4], JPEG[4:]], (JPEG, "image/jpeg")),
    (200, "image/png", None, {}, [PNG], (PNG, "image/png")),
    (302, "image/jpeg", None, {"Location": CDN}, [JPEG], None),
    (206, "image/jpeg", None, {}, [JPEG], None),
    (200, "image/jpeg", 1000, {}, [JPEG], None),
    (200, "image/jpeg", None, {}, [JPEG, b"x" * 100], None),
    (200, "image/jpeg", len(JPEG) + 1, {}, [JPEG], None),
    (200, "image/jpeg", None, {"Content-Encoding": "gzip"}, [JPEG], None),
    (200, "image/jpeg", None, {}, [JPEG[:-2]], None),
    (200, "image/jpeg", None, {}, [PNG], None),
    (200, "image/svg+xml", None, {}, [b"<svg/>"], None),
])
async def test_cdn_download_is_tokenless_bounded_and_checks_mime_and_magic(
    tmp_path, monkeypatch, status, mime, length, headers, chunks, result,
):
    class Context:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    class Response(Context):
        def __init__(self):
            self.status = status
            self.content_length = length
            self.headers = CIMultiDict({"Content-Type": mime, **headers})
            self.content = self

        async def iter_chunked(self, size):
            assert size == 64 * 1024
            for chunk in chunks:
                yield chunk

    class Session(Context):
        def __init__(self, **options):
            assert set(options) == {
                "connector", "trust_env", "cookie_jar", "auto_decompress", "timeout",
            }
            assert options["trust_env"] is False and options["auto_decompress"] is False
            assert isinstance(options["cookie_jar"], aiohttp.DummyCookieJar)
            self.connector = options["connector"]

        def get(self, url, **options):
            assert str(url) == CDN
            assert options == {"allow_redirects": False, "headers": {"Accept-Encoding": "identity"}}
            return Response()

        async def __aexit__(self, *_):
            await self.connector.close()

    monkeypatch.setattr(media.aiohttp, "ClientSession", Session)
    service = MediaWorker(tmp_path / "unused.db", None, bot_id=7, peers=frozenset({PEER}),
                          cdn_hosts=frozenset({HOST}), max_bytes=80)
    assert await service._download(URL(CDN, encoded=True)) == result
