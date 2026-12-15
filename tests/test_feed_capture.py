"""Лента демо-сайта: захват сообщений групп, медиа, срок хранения."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from aiogram.types import (
    Chat,
    ChatMemberUpdated,
    Contact,
    Dice,
    Document,
    Message,
    MessageAutoDeleteTimerChanged,
    PaidMessagesWaived,
    PhotoSize,
    Poll,
    PollOption,
    Sticker,
    Update,
    User,
    VideoNote,
    Voice,
)
from aiohttp import web

from app.bot import create_dispatcher
from app.db.database import connect, init_db
from app.db.repositories import Repositories
from app.handlers.membership import on_bot_membership
from app.middlewares.feed_capture import FeedCaptureMiddleware
from app.services.feed import (
    FALLBACK_MIME,
    MAX_MEDIA_BYTES,
    RETENTION_SECONDS,
    SERVICE_TEXT_FALLBACK,
    SERVICE_TITLE_LIMIT,
    FeedCaptureService,
    feed_text,
    mark_feed_group,
    media_of,
    message_url,
    purge_feed,
    safe_mime_type,
    service_text,
)
from app.services.feed_delivery import TOKEN_ENV, TOKEN_HEADER, URL_ENV, WEBHOOK_PATH, FeedPublisher
from app.utils.settings import Settings

FAKE_TOKEN = "123456789:" + "A" * 35
CHAT_ID = -1001234567890
OWNER_ID = 500
NOW = int(time.time())


@pytest_asyncio.fixture
async def feed_db(db: aiosqlite.Connection) -> aiosqlite.Connection:
    """БД с настоящими миграциями, включая таблицы ленты."""
    return db


async def bind_chat(
    conn: aiosqlite.Connection,
    *,
    chat_id: int = CHAT_ID,
    org: bool = True,
    org_exists: bool = True,
) -> int | None:
    """Создать чат и (опционально) привязать его к действующей организации."""
    repos = Repositories.from_connection(conn)
    await repos.chats.get_or_create(chat_id, title="Чат", now=NOW)
    if not org:
        return None
    cursor = await conn.execute(
        "INSERT INTO portal_orgs(owner_telegram_id, name, created_at) VALUES (?, ?, ?)",
        (OWNER_ID, "Организация", NOW),
    )
    org_id = int(cursor.lastrowid or 0)
    await cursor.close()
    if not org_exists:
        await conn.execute("DELETE FROM portal_orgs WHERE id = ?", (org_id,))
    await conn.execute("UPDATE chats SET org_id = ? WHERE chat_id = ?", (org_id, chat_id))
    await conn.commit()
    return org_id


async def test_capture_notifies_local_http_after_commit(tmp_path, monkeypatch):
    path = tmp_path / "feed.db"
    conn = await connect(path)
    await init_db(conn)
    org_id = await bind_chat(conn)
    notices = asyncio.Queue()

    async def handle(request):
        body = await request.json()
        # Independent connection: the webhook must see a committed row.
        async with aiosqlite.connect(path) as reader, reader.execute(
            "SELECT text FROM message_feed_list WHERE chat_id=? AND message_id=? AND edit_id=?",
            (body["chat_id"], body["message_id"], body["edit_id"]),
        ) as cur:
            row = await cur.fetchone()
        notices.put_nowait((request.headers.get(TOKEN_HEADER), body, row))
        return web.Response(status=204)

    app = web.Application()
    app.router.add_post(WEBHOOK_PATH, handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        monkeypatch.setenv(URL_ENV, f"http://127.0.0.1:{port}")
        monkeypatch.setenv(TOKEN_ENV, "test-secret")
        capture = FeedCaptureService(conn, publisher=FeedPublisher.from_env())
        try:
            assert await capture.capture(make_message(text="original"))
            assert not await capture.capture(make_message(text="duplicate"))
            assert await capture.capture(make_message(text="updated"), edited=True, update_id=123)
            async with asyncio.timeout(3):
                received = [await notices.get(), await notices.get()]
            original, edit = sorted(received, key=lambda notice: notice[1]["edit_id"])
            assert original == (
                "test-secret", dict(chat_id=CHAT_ID, org_id=org_id, message_id=1, edit_id=0),
                ("original",),
            )
            assert edit[1]["edit_id"] > 0 and edit[2] == ("updated",)
        finally:
            await capture.close()
    finally:
        await runner.cleanup()
        await conn.close()


def human(
    user_id: int = 7,
    username: str | None = "alice",
    *,
    first_name: str = "Alice",
    last_name: str | None = None,
) -> User:
    return User(
        id=user_id,
        is_bot=False,
        first_name=first_name,
        last_name=last_name,
        username=username,
    )


_UNSET = object()


def make_message(
    *,
    chat_id: int = CHAT_ID,
    chat_type: str = "supergroup",
    message_id: int = 1,
    user: User | None | object = _UNSET,
    sender_chat: Chat | None = None,
    text: str | None = "привет",
    caption: str | None = None,
    username: str | None = None,
    photo: list[PhotoSize] | None = None,
    document: Document | None = None,
    reply_to: Message | None = None,
    date: datetime | None = None,
    pinned_message: Message | None = None,
    new_chat_members: list[User] | None = None,
    left_chat_member: User | None = None,
    new_chat_title: str | None = None,
    new_chat_photo: list[PhotoSize] | None = None,
    delete_chat_photo: bool | None = None,
    group_chat_created: bool | None = None,
    message_auto_delete_timer_changed: MessageAutoDeleteTimerChanged | None = None,
    paid_messages_waived: PaidMessagesWaived | None = None,
    via_bot: User | None = None,
) -> Message:
    author = human() if user is _UNSET else user
    return Message(
        message_id=message_id,
        date=date or datetime.fromtimestamp(NOW, UTC),
        chat=Chat(id=chat_id, type=chat_type, title="Чат", username=username),
        from_user=author,  # type: ignore[arg-type]
        sender_chat=sender_chat,
        text=text,
        caption=caption,
        photo=photo,
        document=document,
        reply_to_message=reply_to,
        pinned_message=pinned_message,
        new_chat_members=new_chat_members,
        left_chat_member=left_chat_member,
        new_chat_title=new_chat_title,
        new_chat_photo=new_chat_photo,
        delete_chat_photo=delete_chat_photo,
        group_chat_created=group_chat_created,
        message_auto_delete_timer_changed=message_auto_delete_timer_changed,
        paid_messages_waived=paid_messages_waived,
        via_bot=via_bot,
    )


async def fetch_rows(conn: aiosqlite.Connection) -> list[aiosqlite.Row]:
    async with conn.execute("SELECT * FROM message_feed ORDER BY message_id") as cur:
        return list(await cur.fetchall())


class FakeBot:
    """Bot.download на фейке: полезная нагрузка, задержка и сбой по команде."""

    def __init__(
        self,
        payload: bytes = b"\xff\xd8jpeg-bytes",
        *,
        gate: asyncio.Event | None = None,
        fail: bool = False,
    ) -> None:
        self.payload = payload
        self.gate = gate
        self.fail = fail
        self.downloads: list[str] = []

    async def download(
        self,
        file: object,
        destination: object = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        seek: bool = True,
    ) -> object:
        file_id = file if isinstance(file, str) else getattr(file, "file_id", None)
        self.downloads.append(str(file_id))
        if self.fail:
            raise RuntimeError("сеть недоступна")
        if self.gate is not None:
            await self.gate.wait()
        destination.write(self.payload)  # type: ignore[union-attr]
        destination.flush()  # type: ignore[union-attr]
        if seek:
            destination.seek(0)  # type: ignore[union-attr]
        return destination


# --- чистые помощники --------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("image/jpeg", "image/jpeg"),
        ("IMAGE/JPEG; charset=binary", "image/jpeg"),
        ("application/pdf", "application/pdf"),
        ("text/html", FALLBACK_MIME),
        ("image/svg+xml", FALLBACK_MIME),
        (None, FALLBACK_MIME),
        ("", FALLBACK_MIME),
    ],
)
def test_safe_mime_type_allowlist(raw: str | None, expected: str) -> None:
    assert safe_mime_type(raw) == expected


def test_message_url_for_private_supergroup_and_public_chat() -> None:
    private = Chat(id=-1001234567890, type="supergroup", title="Чат")
    assert message_url(private, 42) == "https://t.me/c/1234567890/42"
    public = Chat(id=-1001234567890, type="supergroup", title="Чат", username="demo_chat")
    assert message_url(public, 42) == "https://t.me/demo_chat/42"
    basic_group = Chat(id=-777, type="group", title="Группа")
    assert message_url(basic_group, 42) is None


def test_media_of_prefers_largest_photo_and_maps_safe_types() -> None:
    small = PhotoSize(file_id="p1", file_unique_id="u1", width=10, height=10, file_size=100)
    big = PhotoSize(file_id="p2", file_unique_id="u2", width=90, height=90, file_size=900)
    message = make_message(photo=[small, big], text=None)
    media = media_of(message)
    assert media is not None
    assert (media.file_id, media.mime_type, media.size) == ("p2", "image/jpeg", 900)

    doc = Document(file_id="d1", file_unique_id="ud1", file_size=1234, mime_type="text/html")
    document_media = media_of(make_message(photo=None, document=doc, text=None))
    assert document_media is not None and document_media.mime_type == FALLBACK_MIME


def test_message_without_media_is_not_a_media_ref() -> None:
    assert media_of(make_message()) is None


def test_video_note_without_mime_is_mp4() -> None:
    note = VideoNote(file_id="circle", file_unique_id="u", length=320, duration=1)
    message = make_message(text=None).model_copy(update={"video_note": note})
    media = media_of(message)
    assert media is not None
    assert (media.mime_type, media.extension) == ("video/mp4", "mp4")


def make_sticker(emoji: str | None) -> Sticker:
    return Sticker(
        file_id="s", file_unique_id="u", type="regular", width=64, height=64,
        is_animated=False, is_video=False, emoji=emoji,
    )


@pytest.mark.parametrize(
    ("emoji", "label"),
    [
        ("💜", "Стикер 💜"),
        ("💜😺", "Стикер 💜"),
        ("❤️‍🔥 💜", "Стикер ❤️‍🔥"),
        ("👍🏽😺", "Стикер 👍🏽"),
        ("🇺🇦🇵🇱", "Стикер 🇺🇦"),
        (None, "Стикер"),
        ("не эмодзи", "Стикер"),
    ],
)
def test_feed_text_uses_first_complete_sticker_emoji(emoji: str | None, label: str) -> None:
    message = make_message(text=None).model_copy(update={"sticker": make_sticker(emoji)})
    assert feed_text(message) == (label, True)


def test_feed_text_labels_non_text_content_without_replacing_caption() -> None:
    doc = Document(file_id="d", file_unique_id="u")
    photo = PhotoSize(file_id="p", file_unique_id="u", width=10, height=10)
    assert feed_text(make_message(text=None, document=doc)) == ("Файл", True)
    assert feed_text(make_message(text=None, photo=[photo])) == ("Фото", True)
    assert feed_text(make_message(text=None, photo=[photo], caption="Фото")) == ("Фото", False)
    assert feed_text(make_message(text=None, document=doc, caption=" ")) == ("Файл", True)
    plain = make_message(text=None)
    dice = plain.model_copy(update={"dice": Dice(emoji="🎲", value=4)})
    assert feed_text(dice) == ("Бросок", True)
    contact = Contact(phone_number="123456789", first_name="Alice")
    assert feed_text(plain.model_copy(update={"contact": contact})) == ("Контакт", True)


# --- служебные события -------------------------------------------------------


def test_service_text_keeps_regular_text_and_media() -> None:
    """Служебный текст не подменяет обычный текст, подпись и вложение."""
    photo = [PhotoSize(file_id="p", file_unique_id="u", width=10, height=10, file_size=100)]
    assert service_text(make_message(text="привет")) is None
    assert service_text(make_message(text=None, caption="подпись")) is None
    assert service_text(make_message(text=None, photo=photo)) is None
    assert service_text(make_message(text=None)) is None
    assert feed_text(make_message(text="Опрос")) == ("Опрос", False)


def test_service_text_describes_join_and_leave() -> None:
    joined = make_message(
        text=None,
        new_chat_members=[
            human(8, "bob", first_name="Боб"),
            human(9, None, first_name="Кэрол"),
        ],
    )
    assert service_text(joined) == "Новые участники: Боб (@bob), Кэрол"

    single = make_message(text=None, new_chat_members=[human(8, "bob", first_name="Боб")])
    assert service_text(single) == "Новый участник: Боб (@bob)"

    left = make_message(text=None, left_chat_member=human(8, "bob", first_name="Боб"))
    assert service_text(left) == "Участник покинул чат: Боб (@bob)"


def test_service_text_for_title_is_flat_single_line_and_bounded() -> None:
    title = "Новое\nназвание\u202e" + "я" * 200
    text = service_text(make_message(text=None, new_chat_title=title))

    assert text is not None
    assert text.startswith("Название чата изменено: «Новое название")
    assert "\n" not in text and "\u202e" not in text
    assert text.count("я") <= SERVICE_TITLE_LIMIT
    assert len(text) <= SERVICE_TITLE_LIMIT + 32


def test_service_text_for_photo_and_group_creation() -> None:
    photo = [PhotoSize(file_id="p", file_unique_id="u", width=10, height=10, file_size=1)]
    assert service_text(make_message(text=None, new_chat_photo=photo)) == "Фото чата обновлено"
    assert service_text(make_message(text=None, delete_chat_photo=True)) == "Фото чата удалено"
    assert service_text(make_message(text=None, group_chat_created=True)) == "Группа создана"


def test_service_text_for_pin_keeps_only_message_number() -> None:
    """Закрепление показывает номер: ни цитата, ни автор не утекают."""
    pinned = make_message(
        message_id=41,
        user=human(8, "bob", first_name="Боб"),
        text="секретная цитата",
    )
    message = make_message(message_id=42, text=None, pinned_message=pinned)
    text = service_text(message)

    assert text == "Закреплено сообщение #41"
    assert "секретная" not in text and "bob" not in text and "Боб" not in text


def test_service_text_for_auto_delete_timer() -> None:
    timer = MessageAutoDeleteTimerChanged(message_auto_delete_time=86400)
    assert (
        service_text(make_message(text=None, message_auto_delete_timer_changed=timer))
        == "Автоудаление сообщений: 1 д"
    )
    off = MessageAutoDeleteTimerChanged(message_auto_delete_time=0)
    assert (
        service_text(make_message(text=None, message_auto_delete_timer_changed=off))
        == "Автоудаление отключено"
    )


def test_service_text_has_generic_fallback_for_unknown_event() -> None:
    """Незнакомое служебное поле не оставляет «Без текста»."""
    message = make_message(text=None, paid_messages_waived=PaidMessagesWaived())
    assert service_text(message) == SERVICE_TEXT_FALLBACK


# --- захват метаданных -------------------------------------------------------


async def test_capture_stores_metadata_and_marks_group(
    feed_db: aiosqlite.Connection,
) -> None:
    org_id = await bind_chat(feed_db)
    reply = make_message(message_id=5, text="исходное")
    message = make_message(message_id=6, text="ответ", reply_to=reply)
    service = FeedCaptureService(feed_db, clock=lambda: NOW + 5)

    assert await service.capture(message) is True

    rows = await fetch_rows(feed_db)
    assert len(rows) == 1
    row = rows[0]
    assert row["chat_id"] == CHAT_ID
    assert row["message_id"] == 6
    assert row["org_id"] == org_id  # организация из chats, не из сообщения
    assert row["chat_title"] == "Чат"
    assert (row["user_id"], row["username"]) == (7, "alice")
    assert row["text"] == "ответ"
    assert row["reply_to_message_id"] == 5
    assert (row["reply_to_user_id"], row["reply_to_username"]) == (7, "alice")
    assert row["message_url"] == "https://t.me/c/1234567890/6"
    assert (row["media"], row["media_type"]) == (None, None)

    async with feed_db.execute("SELECT chat_id FROM message_feed_groups") as cur:
        marked = [int(item[0]) for item in await cur.fetchall()]
    assert marked == [CHAT_ID]


async def test_capture_uses_caption_when_text_is_empty(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message(text=None, caption="подпись")) is True
    rows = await fetch_rows(feed_db)
    assert rows[0]["text"] == "подпись"


async def test_capture_stores_service_text_instead_of_empty(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message(text=None, new_chat_title="Новое")) is True
    row = (await fetch_rows(feed_db))[0]
    assert row["text"] == "Название чата изменено: «Новое»"


async def test_capture_does_not_store_pinned_quote(
    feed_db: aiosqlite.Connection,
) -> None:
    """В строке закрепления остаётся номер, а не чужая цитата."""
    await bind_chat(feed_db)
    pinned = make_message(
        message_id=41,
        user=human(8, "bob", first_name="Боб"),
        text="секретная цитата",
    )
    service = FeedCaptureService(feed_db)
    assert (
        await service.capture(make_message(message_id=42, text=None, pinned_message=pinned)) is True
    )

    row = (await fetch_rows(feed_db))[0]
    assert row["text"] == "Закреплено сообщение #41"
    assert "секретная" not in (row["text"] or "")


async def test_capture_prefers_regular_text_over_service_text(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    message = make_message(text="обычный текст", new_chat_title="Новое")
    assert await service.capture(message) is True
    row = (await fetch_rows(feed_db))[0]
    assert row["text"] == "обычный текст"


async def test_reply_author_is_stored_from_reply_message(
    feed_db: aiosqlite.Connection,
) -> None:
    """Автор цитируемого сообщения берётся из reply, а не из текущего автора."""
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    quoted = make_message(message_id=2, user=human(8, "bob"), text="цитата")
    answer = make_message(message_id=3, reply_to=quoted, text="ответ")

    assert await service.capture(answer) is True

    row = (await fetch_rows(feed_db))[0]
    assert row["reply_to_message_id"] == 2
    assert (row["reply_to_user_id"], row["reply_to_username"]) == (8, "bob")
    assert (row["user_id"], row["username"]) == (7, "alice")  # автор ответа не подменён


async def test_anonymous_reply_author_is_not_a_person(feed_db: aiosqlite.Connection) -> None:
    """Анонимный админ (``sender_chat``) не выдаётся за реального человека."""
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    chat = Chat(id=CHAT_ID, type="supergroup", title="Чат", username="demo_chat")
    anonymous = make_message(message_id=2, sender_chat=chat, text="от админа")
    answer = make_message(message_id=3, reply_to=anonymous, text="ответ")

    assert await service.capture(answer) is True

    row = (await fetch_rows(feed_db))[0]
    assert row["reply_to_message_id"] == 2  # id цитируемого сообщения остаётся
    assert (row["reply_to_user_id"], row["reply_to_username"]) == (None, None)


async def test_anonymous_message_author_is_not_a_person(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    chat = Chat(id=CHAT_ID, type="supergroup", title="Чат")
    message = make_message(sender_chat=chat, text="пост канала")

    assert await service.capture(message) is True

    row = (await fetch_rows(feed_db))[0]
    assert (row["user_id"], row["username"]) == (None, None)


async def test_reply_without_author_keeps_ids_only(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    quoted = make_message(message_id=2, user=None, text="удалённый автор")
    assert await service.capture(make_message(message_id=3, reply_to=quoted)) is True
    row = (await fetch_rows(feed_db))[0]
    assert row["reply_to_message_id"] == 2
    assert (row["reply_to_user_id"], row["reply_to_username"]) == (None, None)


async def test_capture_skips_chat_without_active_org(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db, org=False)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message()) is False
    assert await fetch_rows(feed_db) == []

    async with feed_db.execute("SELECT COUNT(*) FROM message_feed_groups") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_capture_skips_deleted_org(feed_db: aiosqlite.Connection) -> None:
    """Действующая организация — та, чья строка в portal_orgs ещё существует."""
    await bind_chat(feed_db, org=True, org_exists=False)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message()) is False
    assert await fetch_rows(feed_db) == []


async def test_capture_ignores_unknown_chat(feed_db: aiosqlite.Connection) -> None:
    """Чат без строки в chats не создаётся: захват не пишет чужие таблицы."""
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message()) is False
    async with feed_db.execute("SELECT COUNT(*) FROM chats") as cur:
        assert (await cur.fetchone())[0] == 0


@pytest.mark.parametrize("chat_type", ["private", "channel"])
async def test_capture_skips_non_group_chats(feed_db: aiosqlite.Connection, chat_type: str) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message(chat_type=chat_type)) is False
    assert await fetch_rows(feed_db) == []


async def test_repeated_message_is_stored_once(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message(text="первое")) is True
    assert await service.capture(make_message(text="дубль")) is False
    rows = await fetch_rows(feed_db)
    assert len(rows) == 1 and rows[0]["text"] == "первое"


async def test_missing_tables_do_not_raise(db: aiosqlite.Connection) -> None:
    """Нет таблиц ленты — захват молчит, обработка апдейта идёт дальше."""
    await bind_chat(db)
    await db.execute("DROP TABLE message_feed")
    await db.execute("DROP TABLE message_feed_groups")
    await db.commit()
    service = FeedCaptureService(db)
    assert await service.capture(make_message()) is False
    assert await service.mark_group(CHAT_ID) is False
    assert await service.purge(now=NOW) == 0
    assert await mark_feed_group(db, CHAT_ID) is False
    assert await purge_feed(db, now=NOW) == 0


async def test_old_schema_without_reply_author_columns_does_not_raise(
    db: aiosqlite.Connection,
) -> None:
    """Миграция ещё не применена: колонок автора ответа нет — молчим, не падаем."""
    await bind_chat(db)
    await db.execute("DROP VIEW message_feed_entries")
    await db.execute("DROP VIEW message_feed_list")
    await db.execute("ALTER TABLE message_feed DROP COLUMN reply_to_user_id")
    await db.execute("ALTER TABLE message_feed DROP COLUMN reply_to_username")
    await db.commit()

    service = FeedCaptureService(db)
    assert await service.capture(make_message(text="старая схема")) is False
    assert await service.purge(now=NOW) == 0


# --- медиа ------------------------------------------------------------------


async def test_media_bytes_are_stored_with_photo_mime(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    bot = FakeBot(payload=b"\xff\xd8real-jpeg")
    service = FeedCaptureService(feed_db, bot=bot)
    photo = [PhotoSize(file_id="ph", file_unique_id="u", width=90, height=90, file_size=6)]

    assert await service.capture(make_message(photo=photo, text=None)) is True
    await service.wait_idle()

    rows = await fetch_rows(feed_db)
    assert bytes(rows[0]["media"]) == b"\xff\xd8real-jpeg"
    assert rows[0]["media_type"] == "image/jpeg"
    assert bot.downloads == ["ph"]


async def test_oversized_declared_size_is_not_downloaded(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    bot = FakeBot()
    service = FeedCaptureService(feed_db, bot=bot, max_media_bytes=1024)
    doc = Document(file_id="big", file_unique_id="u", file_size=2048, mime_type="application/pdf")

    assert await service.capture(make_message(document=doc, text=None)) is True
    await service.wait_idle()

    rows = await fetch_rows(feed_db)
    assert rows[0]["media"] is None and bot.downloads == []


async def test_stream_over_limit_is_dropped_even_with_small_declared_size(
    feed_db: aiosqlite.Connection,
) -> None:
    """Заявленный размер может соврать — предел держит приёмник байтов."""
    await bind_chat(feed_db)
    bot = FakeBot(payload=b"x" * 64)
    service = FeedCaptureService(feed_db, bot=bot, max_media_bytes=16)
    doc = Document(file_id="small", file_unique_id="u", file_size=1, mime_type="application/pdf")

    assert await service.capture(make_message(document=doc, text=None)) is True
    await service.wait_idle()

    rows = await fetch_rows(feed_db)
    assert rows[0]["media"] is None
    assert bot.downloads == ["small"]


async def test_download_failure_keeps_metadata_without_media(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db, bot=FakeBot(fail=True))
    doc = Document(file_id="d", file_unique_id="u", file_size=10, mime_type="application/pdf")

    assert await service.capture(make_message(document=doc, text=None)) is True
    await service.wait_idle()

    rows = await fetch_rows(feed_db)
    assert len(rows) == 1 and rows[0]["media"] is None


async def test_unknown_mime_is_stored_as_octet_stream(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db, bot=FakeBot(payload=b"<html>"))
    doc = Document(file_id="d", file_unique_id="u", file_size=6, mime_type="text/html")

    assert await service.capture(make_message(document=doc, text=None)) is True
    await service.wait_idle()

    rows = await fetch_rows(feed_db)
    assert rows[0]["media_type"] == FALLBACK_MIME


async def test_capture_saves_download_extensions_for_originals_and_edits(feed_db):
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db, bot=FakeBot(payload=b"file"))
    original = Document(file_id="d1", file_unique_id="u1", file_name="Отчёт.XLSX")
    edit = Document(file_id="d2", file_unique_id="u2", mime_type="application/zip")
    assert await service.capture(make_message(document=original))
    assert await service.capture(make_message(document=edit), edited=True, update_id=123)
    await service.wait_idle()

    async with feed_db.execute(
        "SELECT media_type, media_extension FROM message_feed_entries ORDER BY edit_id"
    ) as cur:
        assert [tuple(row) for row in await cur.fetchall()] == [
            (FALLBACK_MIME, "xlsx"), (FALLBACK_MIME, "zip"),
        ]


async def test_media_is_not_attached_after_org_transfer(
    feed_db: aiosqlite.Connection,
) -> None:
    """org_id фиксируется до сети; байты не достаются новой организации."""
    org_id = await bind_chat(feed_db)
    cursor = await feed_db.execute(
        "INSERT INTO portal_orgs(owner_telegram_id, name, created_at) VALUES (?, ?, ?)",
        (OWNER_ID + 1, "Другая", NOW),
    )
    other_org = int(cursor.lastrowid or 0)
    await cursor.close()
    await feed_db.commit()

    gate = asyncio.Event()
    service = FeedCaptureService(feed_db, bot=FakeBot(payload=b"secret", gate=gate))
    photo = [PhotoSize(file_id="ph", file_unique_id="u", width=9, height=9, file_size=6)]
    assert await service.capture(make_message(photo=photo, text=None)) is True

    # Пока идёт загрузка, чат переехал в другую организацию.
    await feed_db.execute("UPDATE chats SET org_id = ? WHERE chat_id = ?", (other_org, CHAT_ID))
    await feed_db.commit()
    gate.set()
    await service.wait_idle()

    rows = await fetch_rows(feed_db)
    assert rows[0]["org_id"] == org_id  # организация записи не переатрибутирована
    assert rows[0]["media"] is None  # байты не вложены чужой организации


async def test_capture_does_not_wait_for_download(feed_db: aiosqlite.Connection) -> None:
    """Метаданные пишутся сразу, сеть догоняет в фоне."""
    await bind_chat(feed_db)
    gate = asyncio.Event()
    service = FeedCaptureService(feed_db, bot=FakeBot(payload=b"payload", gate=gate))
    photo = [PhotoSize(file_id="ph", file_unique_id="u", width=9, height=9, file_size=7)]

    assert await asyncio.wait_for(service.capture(make_message(photo=photo)), timeout=1) is True
    rows = await fetch_rows(feed_db)
    assert rows[0]["media"] is None  # загрузка ещё висит на gate

    gate.set()
    await asyncio.wait_for(service.wait_idle(), timeout=1)
    rows = await fetch_rows(feed_db)
    assert bytes(rows[0]["media"]) == b"payload"


async def test_close_cancels_pending_downloads(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    gate = asyncio.Event()
    service = FeedCaptureService(feed_db, bot=FakeBot(payload=b"payload", gate=gate))
    photo = [PhotoSize(file_id="ph", file_unique_id="u", width=9, height=9, file_size=7)]
    assert await service.capture(make_message(photo=photo)) is True

    await service.close()
    rows = await fetch_rows(feed_db)
    assert rows[0]["media"] is None
    assert service._pending == set()


# --- срок хранения ----------------------------------------------------------


async def test_purge_removes_rows_older_than_14_days(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    for message_id in (1, 2):
        assert await service.capture(make_message(message_id=message_id)) is True

    # Первая строка старше срока, вторая — свежая.
    await feed_db.execute(
        "UPDATE message_feed SET created_at = ? WHERE message_id = 1",
        (NOW - RETENTION_SECONDS - 1,),
    )
    await feed_db.commit()

    assert await purge_feed(feed_db, now=NOW) == 1
    rows = await fetch_rows(feed_db)
    assert [row["message_id"] for row in rows] == [2]


async def test_purge_keeps_rows_inside_window(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db)
    assert await service.capture(make_message()) is True
    await feed_db.execute("UPDATE message_feed SET created_at = ?", (NOW - RETENTION_SECONDS + 1,))
    await feed_db.commit()
    assert await service.purge(now=NOW) == 0


async def test_capture_rejects_expired_update(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    service = FeedCaptureService(feed_db, clock=lambda: NOW)
    cutoff = datetime.fromtimestamp(NOW - RETENTION_SECONDS, UTC)
    assert not await service.capture(make_message(date=cutoff))
    assert not await fetch_rows(feed_db)


# --- отметка группы ---------------------------------------------------------


async def test_mark_group_for_chat_with_org(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    assert await mark_feed_group(feed_db, CHAT_ID) is True
    assert await mark_feed_group(feed_db, CHAT_ID) is True  # повтор идемпотентен


async def test_mark_group_requires_existing_chat(feed_db: aiosqlite.Connection) -> None:
    assert await mark_feed_group(feed_db, CHAT_ID) is False


def member(status: ChatMemberStatus, user: User) -> object:
    return SimpleNamespace(status=status, user=user)


def member_update(chat_type: str = "supergroup") -> ChatMemberUpdated:
    """Событие «бота добавили»: обработчику нужны только чат, автор и статусы."""
    bot_user = User(id=999, is_bot=True, first_name="Bot")
    return SimpleNamespace(  # type: ignore[return-value]
        chat=Chat(id=CHAT_ID, type=chat_type, title="Чат"),
        from_user=human(OWNER_ID),
        date=datetime.fromtimestamp(NOW, UTC),
        old_chat_member=member(ChatMemberStatus.LEFT, bot_user),
        new_chat_member=member(ChatMemberStatus.MEMBER, bot_user),
    )


class SilentBot:
    id = 999

    async def send_message(self, chat_id: int, text: str) -> None:
        return None


async def test_empty_group_is_marked_after_membership_join(
    feed_db: aiosqlite.Connection,
) -> None:
    """Бот добавлен в пустую группу — тип чата доказан без сообщений."""
    from app.db.sqlite_store import SqlitePortalStore

    cursor = await feed_db.execute(
        "INSERT INTO portal_orgs(owner_telegram_id, name, created_at) VALUES (?, ?, ?)",
        (OWNER_ID, "Организация", NOW),
    )
    await cursor.close()
    await feed_db.commit()

    await on_bot_membership(  # type: ignore[arg-type]
        member_update(),
        SilentBot(),
        Repositories.from_connection(feed_db),
        SqlitePortalStore(feed_db),
    )

    async with feed_db.execute("SELECT chat_id FROM message_feed_groups") as cur:
        assert [int(row[0]) for row in await cur.fetchall()] == [CHAT_ID]
    await feed_db.execute("DELETE FROM chats WHERE chat_id = ?", (CHAT_ID,))
    await feed_db.commit()
    async with feed_db.execute("SELECT COUNT(*) FROM message_feed_groups") as cur:
        assert (await cur.fetchone())[0] == 0  # отметки уходят вместе с чатом


async def test_membership_without_sqlite_conn_does_not_touch_marker(
    feed_db: aiosqlite.Connection,
) -> None:
    """PG-порт не получает SQLite-записи: у него нет ``conn``."""

    class FakeLinker:
        async def link_chat(self, chat_id: int, added_by: int, *, now: int | None = None) -> None:
            return None

    await on_bot_membership(  # type: ignore[arg-type]
        member_update(), SilentBot(), Repositories.from_connection(feed_db), FakeLinker()
    )
    async with feed_db.execute("SELECT COUNT(*) FROM message_feed_groups") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_bot_promotion_repairs_legacy_group_marker_without_changing_owner(feed_db) -> None:
    from app.db.sqlite_store import SqlitePortalStore

    org_id = await bind_chat(feed_db)
    repos = Repositories.from_connection(feed_db)
    await repos.chats.update(CHAT_ID, enabled=False)
    event = member_update()
    bot_user = event.new_chat_member.user
    update = SimpleNamespace(
        chat=event.chat,
        from_user=human(OWNER_ID + 1),
        old_chat_member=member(ChatMemberStatus.MEMBER, bot_user),
        new_chat_member=member(ChatMemberStatus.ADMINISTRATOR, bot_user),
    )
    await on_bot_membership(update, SilentBot(), repos, SqlitePortalStore(feed_db))

    async with feed_db.execute("SELECT chat_id FROM message_feed_groups") as cur:
        assert [int(row[0]) for row in await cur.fetchall()] == [CHAT_ID]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.org_id == org_id and chat.added_by is None
    assert not chat.enabled  # A Telegram promotion does not override moderation settings.


# --- middleware и сборка ----------------------------------------------------


class Handler:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, event: object, data: dict) -> str:
        self.calls += 1
        return "handled"


def settings_with_chats(*chat_ids: int) -> Settings:
    return Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=tuple(chat_ids))


async def test_middleware_passes_message_through_and_captures(
    feed_db: aiosqlite.Connection,
) -> None:
    await bind_chat(feed_db)
    handler = Handler()
    middleware = FeedCaptureMiddleware(FeedCaptureService(feed_db))
    data = {"app_settings": settings_with_chats()}

    result = await middleware(handler, make_message(), data)

    assert result == "handled" and handler.calls == 1
    assert len(await fetch_rows(feed_db)) == 1


@pytest.mark.parametrize("allowed", [(CHAT_ID,), ()])
async def test_middleware_respects_allowlist(
    feed_db: aiosqlite.Connection, allowed: tuple[int, ...]
) -> None:
    await bind_chat(feed_db)
    handler = Handler()
    middleware = FeedCaptureMiddleware(FeedCaptureService(feed_db))
    await middleware(handler, make_message(), {"app_settings": settings_with_chats(*allowed)})
    assert len(await fetch_rows(feed_db)) == 1


async def test_middleware_skips_chat_outside_allowlist(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    handler = Handler()
    middleware = FeedCaptureMiddleware(FeedCaptureService(feed_db))
    data = {"app_settings": settings_with_chats(-1009999999999)}

    assert await middleware(handler, make_message(), data) == "handled"
    assert await fetch_rows(feed_db) == []


async def test_middleware_survives_db_error(feed_db: aiosqlite.Connection) -> None:
    """Сбой БД в ленте не ломает модерацию."""
    await bind_chat(feed_db)

    class Broken:
        async def capture(self, message: object) -> bool:
            raise sqlite3.OperationalError("database is locked")

    handler = Handler()
    middleware = FeedCaptureMiddleware(Broken())  # type: ignore[arg-type]
    assert await middleware(handler, make_message(), {}) == "handled"
    assert handler.calls == 1


async def test_dispatcher_captures_before_handlers(feed_db: aiosqlite.Connection) -> None:
    """Сборка приложения подключает ленту к SQLite-диспетчеру."""
    org_id = await bind_chat(feed_db)
    repo = Repositories.from_connection(feed_db)
    await repo.seen_users.touch(CHAT_ID, 7, username="alice", full_name="Alice", now=NOW)

    dispatcher = create_dispatcher(feed_db, settings_with_chats())
    bot = Bot(token=FAKE_TOKEN)
    bot._me = SimpleNamespace(username="ModBot", active_usernames=None)  # type: ignore[assignment]
    try:
        update = Update(update_id=1, message=make_message(text="просто текст"))
        await dispatcher.feed_update(bot, update)
        edited = make_message(text="новый текст").model_copy(update={"edit_date": NOW + 5})
        edit = Update(update_id=2, edited_message=edited)
        await dispatcher.feed_update(bot, edit)
        await dispatcher.feed_update(bot, edit)
        again = edited.model_copy(update={"text": "ещё одна правка"})
        await dispatcher.feed_update(bot, Update(update_id=3, edited_message=again))
    finally:
        await bot.session.close()

    rows = await fetch_rows(feed_db)
    assert len(rows) == 1
    assert rows[0]["org_id"] == org_id and rows[0]["text"] == "просто текст"
    async with feed_db.execute(
        "SELECT text, created_at FROM message_feed_edits WHERE org_id = ? ORDER BY id", (org_id,)
    ) as cur:
        assert [tuple(row) for row in await cur.fetchall()] == [
            ("новый текст", NOW + 5), ("ещё одна правка", NOW + 5),
        ]


async def test_dispatcher_captures_sticker_and_poll_labels(feed_db: aiosqlite.Connection) -> None:
    await bind_chat(feed_db)
    dispatcher = create_dispatcher(feed_db, settings_with_chats())
    poll = Poll(
        id="poll", question="Какой вариант?",
        options=[PollOption(persistent_id="1", text="Первый", voter_count=0)],
        total_voter_count=0, is_closed=False, is_anonymous=True, type="regular",
        allows_multiple_answers=False, allows_revoting=False, members_only=False,
    )
    sticker_message = make_message(text=None).model_copy(update={"sticker": make_sticker("💜😺")})
    poll_message = make_message(message_id=2, text=None).model_copy(update={"poll": poll})
    poll_edit = poll_message.model_copy(update={"edit_date": NOW + 1})
    async with Bot(token=FAKE_TOKEN) as bot:
        await dispatcher.feed_update(bot, Update(update_id=1, message=sticker_message))
        await dispatcher.feed_update(bot, Update(update_id=2, message=poll_message))
        await dispatcher.feed_update(bot, Update(update_id=3, edited_message=poll_edit))

    async with feed_db.execute(
        "SELECT message_id, text, is_content_label FROM message_feed_list "
        "ORDER BY message_id, edit_id"
    ) as cur:
        assert [tuple(row) for row in await cur.fetchall()] == [
            (1, "Стикер 💜", 1), (2, "Опрос", 1), (2, "Опрос", 1),
        ]


async def test_capture_keeps_inline_bot_separate_from_author_and_content(feed_db) -> None:
    await bind_chat(feed_db)
    capture = FeedCaptureService(feed_db)
    sounds = User(id=456, first_name="Sounds", is_bot=True, username="sounds")
    pic = User(id=457, first_name="Pic", is_bot=True, username="pic")
    voice = make_message(text=None, via_bot=sounds).model_copy(update={
        "voice": Voice(file_id="voice", file_unique_id="v", duration=13, mime_type="audio/ogg"),
    })
    photo = make_message(
        message_id=2, text=None, caption="Моя подпись", via_bot=pic,
        photo=[PhotoSize(file_id="photo", file_unique_id="p", width=100, height=100)],
    )
    assert await capture.capture(voice)
    assert await capture.capture(photo)
    assert await capture.capture(photo.model_copy(update={"caption": "Правка"}), edited=True)
    assert await capture.capture(make_message(message_id=3, text="via @sounds"))
    malformed = sounds.model_copy(update={"username": "<img>"})
    assert await capture.capture(make_message(message_id=4, via_bot=malformed))

    async with feed_db.execute(
        "SELECT message_id, text, is_content_label, user_id, via_bot_username "
        "FROM message_feed_list ORDER BY message_id, edit_id"
    ) as cur:
        author_id = human().id
        assert [tuple(row) for row in await cur.fetchall()] == [
            (1, "Голосовое сообщение", 1, author_id, "sounds"),
            (2, "Моя подпись", 0, author_id, "pic"),
            (2, "Правка", 0, author_id, "pic"),
            (3, "via @sounds", 0, author_id, None),
            (4, "привет", 0, author_id, None),
        ]


async def test_build_app_wires_feed_service(tmp_path, monkeypatch) -> None:
    """build_app отдаёт ленте тот же Bot: медиа есть чем скачивать."""
    from app.bot import build_app

    monkeypatch.setenv("SHIELD_STORE", "sqlite")
    settings = Settings(
        bot_token=FAKE_TOKEN, allowed_chat_ids=(), database_path=tmp_path / "app.db"
    )
    app = await build_app(settings)
    try:
        assert app.feed is not None
        assert app.feed.bot is app.bot
        assert app.feed.conn is app.conn
    finally:
        await app.close()


def test_default_limits_are_bounded() -> None:
    assert MAX_MEDIA_BYTES == 10 * 1024 * 1024
    assert RETENTION_SECONDS == 14 * 86400
