import asyncio
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.db.database import connect, init_db
from app.db.vk_storage.scoped import ScopedStore
from app.services.profile_avatar import BATCH_SIZE, MAX_AVATAR_BYTES, REFRESH_SECONDS
from app.vk.domain import avatars
from app.vk.domain.avatars import AvatarRefresh
from app.vk.transport.errors import VkAuthError
from app.vk.transport.events import CHAT_BASE

NOW = 10_000
STALE = NOW - REFRESH_SECONDS
BOT = 5
ACTOR = 42
PHOTO_URL = "https://sun9-12.userapi.com/s/v1/abc.jpg?size=50x50"
JPEG = b"\xff\xd8\xffnew\xff\xd9"
OLD = b"\xff\xd8\xffold\xff\xd9"


@pytest_asyncio.fixture
async def path(tmp_path):
    db_path = tmp_path / "app.db"
    conn = await connect(db_path)
    try:
        await init_db(conn)
    finally:
        await conn.close()
    return db_path


def execute(path, sql, params=()):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = ON")
        return conn.execute(sql, params).fetchall()


def account(path, user_id, *, platform="vk", photo=None, checked_at=STALE):
    execute(path, """INSERT INTO portal_accounts(platform, telegram_id, password_hash, created_at)
                    VALUES (?, ?, 'hash', 1)""", (platform, user_id))
    if photo is not None:
        execute(path, """INSERT INTO portal_avatars(platform, telegram_id, photo, checked_at)
                         VALUES (?, ?, ?, ?)""", (platform, user_id, photo, checked_at))


async def chats(path, *peers, bot_id=BOT, kind="dm"):
    store = await ScopedStore.open(path, bot_id=bot_id)
    try:
        for peer in peers:
            await store.allocate_chat(peer, kind)
    finally:
        await store.close()


def avatar_rows(path):
    return execute(path, """SELECT platform, telegram_id, photo, checked_at FROM portal_avatars
                            ORDER BY platform, telegram_id""")


def profile(user_id=ACTOR, *, url=PHOTO_URL, **fields):
    return {"id": user_id, "photo_50": url, "has_photo": 1} | fields


class VK:
    auth_code = None

    def __init__(self):
        self.call = AsyncMock(side_effect=lambda _, params: [profile(params["user_ids"])])


def refresher(path):
    vk = VK()
    allowed = AsyncMock(return_value=True)
    download = AsyncMock(return_value=("image/jpeg", JPEG))
    worker = AvatarRefresh(path, bot_id=BOT, client=vk, dm_allowed=allowed, download=download,
                            clock=lambda: NOW)
    return worker, vk.call, allowed, download


async def test_refresh_only_due_vk_accounts_in_this_bots_enabled_dm(path):
    account(path, ACTOR, platform="telegram", photo=OLD)
    account(path, ACTOR, photo=OLD)
    account(path, 43)
    account(path, 44, photo=OLD, checked_at=STALE + 1)
    for user_id in (45, 46, 47):
        account(path, user_id)
    account(path, 48, platform="telegram")
    await chats(path, ACTOR, 43, 44, 46, 48, 49)  # 49 has no portal account.
    await chats(path, 45, bot_id=BOT + 1)
    await chats(path, 47, kind="conversation")  # Invalid DM scope even if the numeric ID matches.
    account(path, CHAT_BASE + 1)
    await chats(path, CHAT_BASE + 1)  # A non-user ID cannot qualify even if mislabeled as DM.
    execute(path, "UPDATE chats SET enabled = 0 WHERE bot_id = ? AND native_peer_id = 46", (BOT,))
    worker, call, allowed, download = refresher(path)

    assert await worker.refresh() == 2
    assert [args[1] for args, _ in call.await_args_list] == [
        {"user_ids": peer, "fields": "photo_50,has_photo", "from_group_id": BOT}
        for peer in (ACTOR, 43)
    ]
    assert {args[0] for args, _ in allowed.await_args_list} == {ACTOR, 43}
    assert download.await_count == 2
    assert avatar_rows(path) == [
        ("telegram", ACTOR, OLD, STALE), ("vk", ACTOR, JPEG, NOW),
        ("vk", 43, JPEG, NOW), ("vk", 44, OLD, STALE + 1),
    ]
    assert await worker.refresh() == 0
    assert call.await_count == 2


@pytest.mark.parametrize("reply", [
    [], {}, [profile(ACTOR + 1)], [profile(str(ACTOR))], [profile(float(ACTOR))],
    [profile(), profile()], [profile(deactivated="banned")], [profile(error={})],
    [profile(hidden=1)], [profile(is_closed=True, can_access_closed=False)],
    [profile(has_photo=0)], [profile(has_photo=True)], [profile(url=None)],
    [profile(url="http://sun9-12.userapi.com/photo")],
    [profile(url="https://sun9-12.userapi.com.evil.example/photo")],
    [profile(url="https://evil.example@sun9-12.userapi.com/photo")],
    [profile(url="https://sun9-12.userapi.com:443/photo")],
    [profile(url="https://sun9-12.userapi.com/photo#fragment")],
    [profile(url="https://sun9-12.userapi.com\\@evil.example/photo")],
    [profile(url="https://127.0.0.1/photo")],
])
async def test_unconfirmed_profile_or_url_never_reaches_downloader(path, reply):
    account(path, ACTOR, photo=OLD)
    await chats(path, ACTOR)
    worker, call, _, download = refresher(path)
    call.side_effect = None
    call.return_value = reply

    assert await worker.refresh() == 0
    download.assert_not_awaited()
    assert avatar_rows(path) == [("vk", ACTOR, OLD, STALE)]


@pytest.mark.parametrize("result", [
    None, ("image/png", JPEG), ("image/jpeg", b"<!doctype html>"),
    ("image/jpeg", JPEG + b"\0" * MAX_AVATAR_BYTES + b"\xff\xd9"),
])
async def test_mime_bytes_and_size_checked_before_write(path, result):
    account(path, ACTOR)
    await chats(path, ACTOR)
    worker, _, _, download = refresher(path)
    download.return_value = result

    assert await worker.refresh() == 0
    download.assert_awaited_once_with(PHOTO_URL)
    assert avatar_rows(path) == []


async def test_dm_permission_required_and_rechecked_after_download(path):
    account(path, ACTOR, photo=OLD)
    await chats(path, ACTOR)
    worker, call, allowed, download = refresher(path)
    allowed.return_value = False
    assert await worker.refresh() == 0
    call.assert_not_awaited()
    download.assert_not_awaited()

    allowed.side_effect = [True, False]
    assert await worker.refresh() == 0
    download.assert_awaited_once_with(PHOTO_URL)
    assert avatar_rows(path) == [("vk", ACTOR, OLD, STALE)]


@pytest.mark.parametrize("change", ["disabled", "deleted", "fresh"])
async def test_commit_rechecks_scope_and_never_overwrites_a_newer_refresh(path, change):
    account(path, ACTOR, photo=OLD)
    await chats(path, ACTOR)
    worker, _, _, download = refresher(path)

    def race(_):
        if change == "disabled":
            execute(path, "UPDATE chats SET enabled = 0 WHERE platform = 'vk' AND bot_id = ?",
                    (BOT,))
        elif change == "deleted":
            execute(path, "DELETE FROM portal_accounts WHERE platform = 'vk' AND telegram_id = ?",
                    (ACTOR,))
        else:
            execute(path, "UPDATE portal_avatars SET checked_at = ? WHERE platform = 'vk'",
                    (NOW,))
        return "image/jpeg", JPEG

    download.side_effect = race
    assert await worker.refresh() == 0
    assert avatar_rows(path) == ([] if change == "deleted" else [
        ("vk", ACTOR, OLD, NOW if change == "fresh" else STALE),
    ])


async def test_timeout_and_exception_keep_cache_and_rotate_bounded_batch(path, monkeypatch, caplog):
    peers = range(ACTOR, ACTOR + BATCH_SIZE + 1)
    for peer in peers:
        account(path, peer, photo=OLD)
    await chats(path, *peers)
    worker, call, _, download = refresher(path)
    monkeypatch.setattr(avatars, "_USER_TIMEOUT_SECONDS", 0.05)

    async def timeout(_):
        await asyncio.Event().wait()

    async def fail(url):
        raise ValueError(url)

    download.side_effect = timeout
    with caplog.at_level("DEBUG", logger=avatars.__name__):
        assert await worker.refresh() == 0
        assert [args[1]["user_ids"] for args, _ in call.await_args_list] == list(peers)[:-1]
        download.side_effect = fail
        assert await worker.refresh() == 0
        assert call.await_args.args[1]["user_ids"] == peers[-1]

    assert PHOTO_URL not in caplog.text
    assert avatar_rows(path) == [("vk", peer, OLD, STALE) for peer in peers]


async def test_auth_failure_propagates(path):
    account(path, ACTOR, photo=OLD)
    await chats(path, ACTOR)
    worker, call, _, download = refresher(path)
    call.side_effect = VkAuthError(5)

    with pytest.raises(VkAuthError):
        await worker.refresh()
    download.assert_not_awaited()
    assert avatar_rows(path) == [("vk", ACTOR, OLD, STALE)]
