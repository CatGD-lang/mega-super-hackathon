"""Потребитель очереди ручных действий: захват, перепроверки, исходы.

Бот здесь поддельный: проверяем ровно то, что делает консьюмер — атомарный
захват в своём соединении, повторные проверки перед вызовом Telegram и
классификацию исходов (включая ``unknown`` без повтора).
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

aiogram = pytest.importorskip("aiogram")
from aiogram.exceptions import TelegramNetworkError  # noqa: E402

from app.db.database import connect, init_db  # noqa: E402
from app.db.repositories import Repositories  # noqa: E402
from app.services import portal  # noqa: E402
from app.services.feed_action_status import (  # noqa: E402
    RUNNING_STALE_SECONDS,
    public_status,
)
from app.services.feed_actions import (  # noqa: E402
    FEED_TTL_SECONDS,
    FeedActionConsumer,
)
from app.services.rating import Rating, RatingService  # noqa: E402

ACTOR = 101
TARGET = 555
CHAT = -1001
BOT_ID = 424242


class FakeBot:
    """Минимальный Bot: id, get_chat_member и действия, пишущие в ``calls``."""

    id = BOT_ID

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.members: dict[int, object] = {}
        self.action_error: Exception | None = None
        self.notice_error: Exception | None = None

    def member(self, user_id: int, status: str, **rights: bool) -> None:
        self.members[user_id] = SimpleNamespace(status=status, **rights)

    async def get_chat(self, chat_id: int) -> object:
        self.calls.append(("get_chat", chat_id))
        return SimpleNamespace(permissions=SimpleNamespace(can_send_messages=True))

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        self.calls.append(("get_chat_member", chat_id, user_id))
        member = self.members.get(user_id)
        if isinstance(member, Exception):
            raise member
        if member is None:
            return SimpleNamespace(status="left")
        return member

    async def _act(self, name: str, *args: object, **kwargs: object) -> bool:
        self.calls.append((name, *args, *sorted(kwargs.items())))
        if self.action_error is not None:
            raise self.action_error
        return True

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        return await self._act("delete_message", chat_id, message_id)

    async def send_message(self, *, chat_id: int, text: str, request_timeout: int) -> None:
        self.calls.append(("send_message", chat_id, text))
        if self.notice_error is not None:
            raise self.notice_error

    async def pin_chat_message(
        self, chat_id: int, message_id: int, **kwargs: object
    ) -> bool:
        return await self._act("pin_chat_message", chat_id, message_id, **kwargs)

    async def unpin_chat_message(
        self, chat_id: int, business_connection_id: str | None = None, message_id: int | None = None
    ) -> bool:
        assert business_connection_id is None
        return await self._act("unpin_chat_message", chat_id, message_id)

    async def restrict_chat_member(
        self, chat_id: int, user_id: int, **kwargs: object
    ) -> bool:
        return await self._act("restrict_chat_member", chat_id, user_id, **kwargs)

    async def ban_chat_member(self, chat_id: int, user_id: int, **kwargs: object) -> bool:
        return await self._act("ban_chat_member", chat_id, user_id, **kwargs)

    async def unban_chat_member(self, chat_id: int, user_id: int, **kwargs: object) -> bool:
        return await self._act("unban_chat_member", chat_id, user_id, **kwargs)


class Seeds:
    def __init__(self, path: Path, db, org_id: int, session: str, now: int) -> None:
        self.path = path
        self.db = db
        self.org_id = org_id
        self.session = session
        self.now = now

    def digest(self) -> str:
        return hashlib.sha256(self.session.encode("utf-8")).hexdigest()

    async def enqueue(
        self,
        action: str = "delete",
        *,
        message_id: int = 10,
        target: int | None = TARGET,
        session_digest: str | None = None,
        punishment_id: int | None = None,
    ) -> int:
        cursor = await self.db.execute(
            """INSERT INTO feed_actions
                   (chat_id, message_id, org_id, actor_telegram_id, action,
                     target_user_id, session_digest, status, created_at, updated_at, punishment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)""",
            (
                CHAT,
                message_id,
                self.org_id,
                ACTOR,
                action,
                target,
                self.digest() if session_digest is None else session_digest,
                self.now,
                self.now,
                punishment_id,
            ),
        )
        await self.db.commit()
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def row(self, action_id: int):
        async with self.db.execute(
            "SELECT status, error_code, attempts, claim_token FROM feed_actions WHERE id = ?",
            (action_id,),
        ) as cur:
            return await cur.fetchone()


async def seed(tmp_path: Path) -> Seeds:
    path = tmp_path / "actions.db"
    now = int(time.time())
    db = await connect(path)
    await init_db(db)
    org_id = (await portal.create_org(db, ACTOR))["id"]
    session = await portal.create_session(db, ACTOR, active_org_id=org_id)
    await db.execute(
        "INSERT INTO chats(chat_id, title, org_id, created_at, updated_at) "
        "VALUES (?, 'Own', ?, ?, ?)",
        (CHAT, org_id, now, now),
    )
    await db.execute("INSERT INTO message_feed_groups(chat_id) VALUES (?)", (CHAT,))
    await db.executemany(
        """INSERT INTO message_feed(chat_id, message_id, org_id, user_id, created_at, text)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [
            (CHAT, 10, org_id, TARGET, now, "fresh"),
            (CHAT, 11, org_id, TARGET, now - FEED_TTL_SECONDS - 1, "expired"),
        ],
    )
    await db.commit()
    return Seeds(path, db, org_id, session, now)


def consumer(
    seeds: Seeds,
    bot: FakeBot,
    *,
    allowed: tuple[int, ...] = (),
    now: int | None = None,
) -> FeedActionConsumer:
    clock_now = seeds.now if now is None else now
    return FeedActionConsumer(
        bot,  # type: ignore[arg-type]
        db_path=seeds.path,
        allowed_chat_ids=allowed,
        clock=lambda: clock_now,
    )


async def test_claim_is_atomic(seeds):
    bot = FakeBot()
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("pin", message_id=10, target=None)
    try:
        claimed = await worker.claim()
        assert claimed is not None
        assert claimed.id == action_id
        assert claimed.claim_token
        # Второй претендент на ту же строку ничего не получает.
        assert await worker.claim() is None
        row = await seeds.row(action_id)
        assert row["status"] == "running"
        assert row["attempts"] == 1
        assert row["claim_token"] == claimed.claim_token
    finally:
        await worker.close()


@pytest.mark.parametrize("kind,status,method", [
    ("mute", "restricted", "restrict_chat_member"), ("ban", "kicked", "unban_chat_member"),
])
@pytest.mark.parametrize("outcome", ["success", "unknown", "replaced", "admin"])
async def test_release_only_revokes_confirmed_current_punishment(
    seeds, kind, status, method, outcome,
):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_restrict_members=True)
    bot.member(TARGET, "administrator" if outcome == "admin" else status, can_send_messages=False)
    repo = Repositories.from_connection(seeds.db).punishments
    punishment_id = await repo.add(
        CHAT, TARGET, kind, source="manual", until=seeds.now + 3600, now=seeds.now - 3600,
    )
    action_id = await seeds.enqueue("un" + kind, punishment_id=punishment_id)
    if outcome == "replaced":
        await repo.add(CHAT, TARGET, kind, source="manual", now=seeds.now)
    if outcome == "unknown":
        bot.action_error = TelegramNetworkError(method=object(), message="offline")
    worker = consumer(seeds, bot)
    try:
        assert await worker.run_once()
        expected = {"success": "succeeded", "unknown": "unknown"}.get(outcome, "failed")
        assert (await seeds.row(action_id))["status"] == expected
        row = await repo.get(punishment_id)
        assert row.revoked_at == (seeds.now if outcome == "success" else None)
        calls = [call for call in bot.calls if call[0] == method]
        assert len(calls) == (1 if outcome in {"success", "unknown"} else 0)
        if calls and kind == "ban":
            assert ("only_if_banned", True) in calls[0]
        if calls and kind == "mute":
            assert dict(calls[0][3:])["permissions"].can_send_messages is True
        assert len([c for c in bot.calls if c[0] == "send_message"]) == (outcome == "success")
    finally:
        await worker.close()


async def test_delete_success(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_delete_messages=True)
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("delete", target=None)
    try:
        assert await worker.run_once() is True
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"], row["attempts"]) == ("succeeded", None, 1)
        assert bot.calls[-2:] == [
            ("delete_message", CHAT, 10),
            ("send_message", CHAT, "Модерация: Сообщение №10 удалено."),
        ]
        # Очередь пуста, повторной отправки нет.
        assert await worker.run_once() is False
        assert [c[0] for c in bot.calls].count("delete_message") == 1
    finally:
        await worker.close()


async def test_unpin_targets_the_selected_message(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_pin_messages=True)
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("unpin", target=None)
    try:
        assert await worker.run_once() is True
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"], row["attempts"]) == ("succeeded", None, 1)
        assert bot.calls == [
            ("get_chat_member", CHAT, BOT_ID),
            ("unpin_chat_message", CHAT, 10),
            ("send_message", CHAT, "Модерация: Сообщение №10 откреплено."),
        ]
    finally:
        await worker.close()


async def test_unknown_network_error_is_never_retried(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "creator")
    bot.action_error = TelegramNetworkError("DeleteMessage", "timeout")
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("delete", target=None)
    try:
        await worker.run_once()
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"]) == ("unknown", "network")
        assert await worker.run_once() is False
        assert [c[0] for c in bot.calls].count("delete_message") == 1
        assert not [c for c in bot.calls if c[0] == "send_message"]
    finally:
        await worker.close()


async def test_notice_failure_does_not_change_success_or_retry(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_pin_messages=True)
    bot.notice_error = TimeoutError()
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("pin", target=None)
    try:
        assert await worker.run_once() is True
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"], row["attempts"]) == ("succeeded", None, 1)
        assert await worker.run_once() is False
        assert [c[0] for c in bot.calls] == ["get_chat_member", "pin_chat_message", "send_message"]
    finally:
        await worker.close()


async def test_kick_uses_single_unban(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_restrict_members=True)
    bot.member(TARGET, "member")
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("kick")
    try:
        await worker.run_once()
        assert (await seeds.row(action_id))["status"] == "succeeded"
        unban = [c for c in bot.calls if c[0] == "unban_chat_member"]
        assert len(unban) == 1
        assert ("only_if_banned", False) in unban[0]
        assert not [c for c in bot.calls if c[0] == "ban_chat_member"]
        assert bot.calls[-1] == (
            "send_message", CHAT, f"Модерация: Участник (ID {TARGET}) исключён из чата."
        )
    finally:
        await worker.close()


@pytest.mark.parametrize("confirmed", [True, False])
async def test_only_confirmed_feed_ban_counts_for_rating(seeds, confirmed):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_restrict_members=True)
    bot.member(TARGET, "member")
    if not confirmed:
        bot.action_error = TelegramNetworkError("BanChatMember", "timeout")
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("ban")
    try:
        assert await worker.run_once()
        assert (await seeds.row(action_id))["status"] == ("succeeded" if confirmed else "unknown")
        assert not await worker.run_once()
        assert await RatingService(seeds.db).get(CHAT, TARGET) == (
            Rating(24, 24) if confirmed else Rating(0, 0)
        )
    finally:
        await worker.close()


async def test_admin_target_is_not_punished(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_restrict_members=True)
    bot.member(TARGET, "administrator")
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("ban")
    try:
        await worker.run_once()
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"]) == ("failed", "target_is_admin")
        assert not [c for c in bot.calls if c[0] == "ban_chat_member"]
        assert not [c for c in bot.calls if c[0] == "send_message"]
    finally:
        await worker.close()


async def test_expired_feed_row_is_not_executed(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "creator")
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("delete", message_id=11, target=None)
    try:
        await worker.run_once()
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"]) == ("failed", "feed_expired")
        assert not [c for c in bot.calls if c[0].startswith("delete")]
    finally:
        await worker.close()


async def test_dead_session_and_foreign_chat_are_rejected(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "creator")
    worker = consumer(seeds, bot)
    dead = await seeds.enqueue("delete", target=None, session_digest="0" * 64)
    try:
        await worker.run_once()
        assert (await seeds.row(dead))["error_code"] == "session_invalid"
        # Строка чужого/неразрешённого чата не исполняется.
        not_allowed = await seeds.enqueue("delete", message_id=10, target=None)
        strict = FeedActionConsumer(
            bot,  # type: ignore[arg-type]
            db_path=seeds.path,
            allowed_chat_ids=(CHAT + 1,),
            clock=lambda: seeds.now,
        )
        try:
            await strict.run_once()
            assert (await seeds.row(not_allowed))["error_code"] == "chat_not_allowed"
        finally:
            await strict.close()
    finally:
        await worker.close()


async def test_no_rights_in_telegram(seeds):
    bot = FakeBot()
    bot.member(BOT_ID, "administrator", can_delete_messages=False)
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("delete", target=None)
    try:
        await worker.run_once()
        row = await seeds.row(action_id)
        assert (row["status"], row["error_code"]) == ("failed", "no_rights")
        assert not [c for c in bot.calls if c[0] == "delete_message"]
    finally:
        await worker.close()


async def test_second_consumer_does_not_touch_live_running(seeds):
    """Чужой живой ``running`` не переписывается и не переисполняется."""
    bot = FakeBot()
    worker = consumer(seeds, bot)
    action_id = await seeds.enqueue("delete", target=None)
    await seeds.db.execute(
        "UPDATE feed_actions SET status = 'running', claim_token = 'foreign', "
        "claimed_at = ?, attempts = 1 WHERE id = ?",
        (seeds.now, action_id),
    )
    await seeds.db.commit()
    try:
        assert await worker.run_once() is False
        row = await seeds.row(action_id)
        assert (row["status"], row["claim_token"]) == ("running", "foreign")
        assert bot.calls == []
        # Отображение: свежий захват — running, зависший — unknown без записи.
        assert public_status("running", seeds.now, now=seeds.now) == "running"
        stale_at = seeds.now - RUNNING_STALE_SECONDS - 1
        assert public_status("running", stale_at, now=seeds.now) == "unknown"
        assert (await seeds.row(action_id))["status"] == "running"
    finally:
        await worker.close()


@pytest.fixture
async def seeds(tmp_path):
    state = await seed(tmp_path)
    try:
        yield state
    finally:
        await state.db.close()
