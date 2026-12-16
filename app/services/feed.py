"""Лента сообщений для демо-сайта: захват новых сообщений групп в SQLite.

Модуль решает три задачи и ничего больше:

* :class:`FeedStore` — узкие SQL-операции над ``message_feed`` и
  ``message_feed_groups`` (метаданные сообщения, отметка «это группа»,
  вложение байтов медиа, чистка по сроку);
* :class:`FeedCaptureService` — оркестрация: ``org_id`` фиксируется в метаданных
  **до** сети, медиа скачивается в фоне с ограничением размера и
  параллельности, байты вкладываются только если чат всё ещё в той же
  организации;
* :func:`mark_feed_group` / :func:`purge_feed` — точки входа для события
  членства и фонового обслуживания.

Границы ответственности:

* Таблицы ``message_feed`` и ``message_feed_groups`` создаёт оркестратор
  (владелец схемы). Модуль их не создаёт, не мигрирует и не «чинит». Нет
  таблицы — захват просто ничего не пишет, ошибка логируется один раз:
  модерация и команды не должны зависеть от демо-ленты.
* Чужие данные не переатрибутируются: организация читается из ``chats``
  атомарным ``INSERT ... SELECT``, строка ``chats`` не создаётся и
  ``org_id`` не меняется. Чат без действующей организации (нет строки в
  ``chats``, ``org_id IS NULL`` или организация удалена) не попадает в ленту.
* Байты медиа хранятся в БД, чтобы сайт отдавал их только по авторизации;
  ``media_type`` — либо безопасный MIME из allowlist, либо
  ``application/octet-stream``.
* Срок хранения — :data:`RETENTION_SECONDS`; чистит
  :func:`purge_feed` с того же таймера обслуживания, что снимает истёкшие
  режимы (см. ``App._expire_loop``).
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiosqlite
from aiogram.types import Message
from emoji import analyze

from app.services.feed_delivery import FeedPublisher
from app.services.feed_media import media_extension
from app.services.feed_policy import PURGE_BATCH_SIZE, RETENTION_SECONDS

logger = logging.getLogger(__name__)

#: Типы чатов, сообщения которых попадают в ленту.
GROUP_TYPES = frozenset({"group", "supergroup"})

#: Предел байтов медиа: больше не качаем и не храним (10 MiB).
MAX_MEDIA_BYTES = 10 * 1024 * 1024

#: Сколько ждём загрузку одного файла; дольше — бросаем, чтобы не копить задачи.
DOWNLOAD_TIMEOUT = 30.0

#: Сколько загрузок идёт одновременно: сеть не должна мешать обработке апдейтов.
DOWNLOAD_CONCURRENCY = 2
MAX_PENDING_DOWNLOADS = 32

#: MIME по умолчанию: всё, что не прошло allowlist, отдаётся как вложение.
FALLBACK_MIME = "application/octet-stream"

#: Безопасные типы: браузер не исполнит их как документ при отдаче сайтом.
SAFE_MIME_TYPES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "video/mp4",
        "video/webm",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/x-wav",
        "application/pdf",
    }
)

#: Признаки того, что схема ленты ещё не готова: таблиц нет или колонок не хватает.
SCHEMA_MISSING_MARKERS = ("no such table", "no such column", "has no column named")

#: Пределы служебного текста: чужие имена и названия не раздувают запись.
SERVICE_NAME_LIMIT = 64
SERVICE_TITLE_LIMIT = 100

#: Общий текст для служебного события, которое не названо точнее.
SERVICE_TEXT_FALLBACK = "Служебное сообщение"

#: Поля ``Message``, означающие служебное событие, а не контент.
SERVICE_EVENT_FIELDS = (
    "new_chat_members",
    "left_chat_member",
    "chat_owner_left",
    "chat_owner_changed",
    "new_chat_title",
    "new_chat_photo",
    "delete_chat_photo",
    "group_chat_created",
    "supergroup_chat_created",
    "channel_chat_created",
    "message_auto_delete_timer_changed",
    "migrate_to_chat_id",
    "migrate_from_chat_id",
    "pinned_message",
    "users_shared",
    "chat_shared",
    "connected_website",
    "write_access_allowed",
    "passport_data",
    "proximity_alert_triggered",
    "boost_added",
    "chat_background_set",
    "checklist_tasks_done",
    "checklist_tasks_added",
    "direct_message_price_changed",
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "general_forum_topic_hidden",
    "general_forum_topic_unhidden",
    "giveaway_created",
    "giveaway",
    "giveaway_winners",
    "giveaway_completed",
    "managed_bot_created",
    "paid_message_price_changed",
    "paid_messages_waived",
    "poll_option_added",
    "poll_option_deleted",
    "suggested_post_approved",
    "suggested_post_approval_failed",
    "suggested_post_declined",
    "suggested_post_paid",
    "suggested_post_refunded",
    "video_chat_scheduled",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_participants_invited",
    "web_app_data",
    "community_chat_added",
    "community_chat_removed",
    "community_chat_joined",
    "gift",
    "unique_gift",
    "gift_upgrade_sent",
    "widget",
    "ton_wallet_transfer",
)

#: Подписи для контента без текста. Более конкретные поля идут первыми:
#: Telegram может одновременно прислать animation и document или venue и location.
CONTENT_LABELS = {
    "sticker": "Стикер",
    "poll": "Опрос",
    "animation": "Анимация",
    "live_photo": "Живое фото",
    "paid_media": "Платное медиа",
    "photo": "Фото",
    "video_note": "Видеосообщение",
    "video": "Видео",
    "voice": "Голосовое сообщение",
    "audio": "Аудио",
    "document": "Файл",
    "story": "История",
    "dice": "Бросок",
    "contact": "Контакт",
    "game": "Игра",
    "venue": "Место",
    "location": "Геопозиция",
    "invoice": "Счёт",
    "successful_payment": "Платёж",
    "refunded_payment": "Возврат платежа",
    "checklist": "Чек-лист",
    "rich_message": "Форматированное сообщение",
}

#: Username для служебного текста и inline-ботов: только алфавит Telegram.
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")

# Атомарная вставка метаданных: организация берётся из текущего состояния
# ``chats`` в том же операторе, поэтому переатрибуция между чтением и записью
# невозможна. Пустой результат = чат не привязан к организации или сообщение
# уже записано.
INSERT_METADATA_SQL = """
INSERT OR IGNORE INTO message_feed(
    platform, chat_id, message_id, org_id, chat_title, user_id, username,
    created_at, text, reply_to_message_id, reply_to_user_id, reply_to_username,
    message_url, media, media_type, is_content_label, via_bot_username
)
SELECT c.platform, ?, ?, c.org_id, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?
  FROM chats c
  JOIN portal_orgs o ON o.id = c.org_id
 WHERE c.platform = 'telegram' AND c.chat_id = ?
RETURNING org_id
"""

INSERT_EDIT_SQL = """
INSERT OR IGNORE INTO message_feed_edits(
    platform, chat_id, message_id, org_id, chat_title, user_id, username,
    created_at, text, reply_to_message_id, reply_to_user_id, reply_to_username,
    message_url, media, media_type, is_content_label, via_bot_username, revision_key
)
SELECT c.platform, ?, ?, c.org_id, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?
  FROM chats c
  JOIN portal_orgs o ON o.id = c.org_id
 WHERE c.platform = 'telegram' AND c.chat_id = ? AND c.enabled = 1
RETURNING org_id, id
"""

# Отметка «в этом чате бывают группы» без истории сообщений. Нужна и пустым
# группам: доказательство типа чата не зависит от того, создана ли организация.
MARK_GROUP_SQL = """
INSERT OR IGNORE INTO message_feed_groups(platform, chat_id)
SELECT platform, chat_id FROM chats WHERE platform = 'telegram' AND chat_id = ?
"""

# Вложение медиа: только та же организация, что зафиксирована при вставке, и
# только пока чат всё ещё в ней. Организация после сетевого вызова не решается.
ATTACH_MEDIA_SQL = """
UPDATE message_feed
   SET media = ?, media_type = ?, media_extension = ?
 WHERE platform = 'telegram' AND chat_id = ? AND message_id = ? AND org_id = ?
   AND EXISTS (
        SELECT 1
          FROM chats c
          JOIN portal_orgs o ON o.id = c.org_id
         WHERE c.platform = 'telegram' AND c.chat_id = ? AND c.org_id = ?
       )
"""

ATTACH_EDIT_MEDIA_SQL = """
UPDATE message_feed_edits
   SET media = ?, media_type = ?, media_extension = ?
  WHERE platform = 'telegram' AND chat_id = ? AND message_id = ? AND org_id = ? AND id = ?
   AND EXISTS (
        SELECT 1 FROM chats c JOIN portal_orgs o ON o.id = c.org_id
         WHERE c.platform = 'telegram' AND c.chat_id = ? AND c.org_id = ? AND c.enabled = 1
       )
"""

def chat_type_of(chat: Any) -> str:
    """Тип чата строкой: ``ChatType`` из aiogram и обычная строка дают одно."""
    raw = getattr(chat, "type", "")
    return str(getattr(raw, "value", raw))


def safe_mime_type(raw: str | None) -> str:
    """MIME из allowlist или ``application/octet-stream``."""
    if not raw:
        return FALLBACK_MIME
    base = raw.split(";", 1)[0].strip().lower()
    return base if base in SAFE_MIME_TYPES else FALLBACK_MIME


def message_url(chat: Any, message_id: int) -> str | None:
    """Ссылка на сообщение, если её можно построить без запросов к Telegram."""
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    if chat_type_of(chat) != "supergroup":
        return None
    # -100<internal_id> -> внутренний id супергруппы для приватных ссылок.
    raw = str(abs(int(getattr(chat, "id", 0))))
    internal = raw[3:] if raw.startswith("100") else ""
    if not internal:
        return None
    return f"https://t.me/c/{internal}/{message_id}"


@dataclass(frozen=True, slots=True)
class FeedMedia:
    """Что скачать: файл и его заявленный тип с размером."""

    file_id: str
    mime_type: str
    size: int | None
    extension: str | None = None


def media_of(message: Message) -> FeedMedia | None:
    """Выбрать самое крупное вложение сообщения; ``None``, если медиа нет."""
    photos = getattr(message, "photo", None)
    if photos:
        largest = max(photos, key=lambda item: getattr(item, "file_size", 0) or 0)
        return FeedMedia(
            file_id=largest.file_id,
            mime_type="image/jpeg",
            size=getattr(largest, "file_size", None),
        )
    for attr in ("document", "video", "animation", "audio", "voice", "video_note"):
        item = getattr(message, attr, None)
        if item is None or not getattr(item, "file_id", None):
            continue
        mime = getattr(item, "mime_type", None)
        if not mime and attr == "video_note":
            mime = "video/mp4"  # Telegram VideoNote is always MPEG-4 and has no MIME field.
        return FeedMedia(
            file_id=item.file_id,
            mime_type=safe_mime_type(mime),
            size=getattr(item, "file_size", None),
            extension=media_extension(mime, getattr(item, "file_name", None)),
        )
    return None


def message_text(message: Message) -> str | None:
    """Текст сообщения; подпись к медиа считается текстом."""
    body = getattr(message, "text", None) or getattr(message, "caption", None)
    return body or None


def _plain(value: Any, limit: int) -> str:
    """Плоская строка: без управляющих/bidi-символов, переводов строк и хвоста."""
    if value is None:
        return ""
    cleaned = "".join(
        " " if unicodedata.category(char).startswith("C") else char for char in str(value)
    )
    text = " ".join(cleaned.split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _title(value: Any) -> str:
    """Название в кавычках; пустое название не оставляет пустых кавычек."""
    text = _plain(value, SERVICE_TITLE_LIMIT)
    return f"«{text}»" if text else ""


def _user_label(user: Any) -> str:
    """Имя участника для служебного текста: имя и, если есть, ``@username``."""
    if user is None:
        return "участник"
    name = _plain(
        getattr(user, "full_name", None) or getattr(user, "first_name", None),
        SERVICE_NAME_LIMIT,
    )
    username = getattr(user, "username", None)
    handle = f"@{username}" if isinstance(username, str) and USERNAME_RE.fullmatch(username) else ""
    if name and handle:
        return f"{name} ({handle})"
    return name or handle or "участник"


def _duration(seconds: Any) -> str:
    """Длительность из секунд короткой записью: ``1 д``, ``2 ч``, ``90 мин``."""
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds <= 0:
        return ""
    for unit, size in (("д", 86400), ("ч", 3600), ("мин", 60)):
        if seconds % size == 0:
            return f"{seconds // size} {unit}"
    return f"{seconds} с"


def _content_field(message: Message) -> str | None:
    return next((name for name in CONTENT_LABELS if getattr(message, name, None)), None)


def _is_service_event(message: Message) -> bool:
    """Сообщение несёт служебное событие Telegram."""
    return any(getattr(message, name, None) for name in SERVICE_EVENT_FIELDS)


def service_text(message: Message) -> str | None:
    """Понятный текст служебного события; ``None`` для обычного сообщения.

    Лента показывает колонку ``text``, поэтому события Telegram без текста
    («вступил», «закреплено», «фото обновлено») иначе выглядели бы как
    «Без текста». Правила:

    * обычный текст, подпись и любое вложение не подменяются — для них
      возвращается ``None``;
    * результат — plain text без HTML: управляющие и bidi-символы заменены
      пробелами, переводы строк схлопнуты, длина ограничена (одно событие —
      одна строка);
    * для закрепления берётся только номер сообщения: текст и автор чужой
      цитаты в ленту не попадают.
    """
    if message_text(message) is not None or _content_field(message) is not None:
        return None

    pinned = getattr(message, "pinned_message", None)
    if pinned is not None:
        pinned_id = getattr(pinned, "message_id", None)
        if isinstance(pinned_id, int) and not isinstance(pinned_id, bool) and pinned_id > 0:
            return f"Закреплено сообщение #{pinned_id}"
        return "Сообщение закреплено"

    members = getattr(message, "new_chat_members", None)
    if members:
        labels = [_user_label(user) for user in list(members)[:4]]
        if len(members) == 1:
            return f"Новый участник: {labels[0]}"
        suffix = "" if len(members) <= 4 else f" и ещё {len(members) - 4}"
        return f"Новые участники: {', '.join(labels)}{suffix}"

    left = getattr(message, "left_chat_member", None)
    if left is not None:
        return f"Участник покинул чат: {_user_label(left)}"

    title = getattr(message, "new_chat_title", None)
    if title is not None:
        quoted = _title(title)
        return f"Название чата изменено: {quoted}" if quoted else "Название чата изменено"

    if getattr(message, "new_chat_photo", None):
        return "Фото чата обновлено"
    if getattr(message, "delete_chat_photo", None):
        return "Фото чата удалено"
    if getattr(message, "group_chat_created", None) or getattr(
        message, "supergroup_chat_created", None
    ):
        return "Группа создана"
    if getattr(message, "channel_chat_created", None):
        return "Канал создан"
    if getattr(message, "migrate_to_chat_id", None):
        return "Группа преобразована в супергруппу"
    if getattr(message, "migrate_from_chat_id", None):
        return "Группа создана из обычной группы"

    timer = getattr(message, "message_auto_delete_timer_changed", None)
    if timer is not None:
        seconds = getattr(timer, "message_auto_delete_time", 0)
        duration = _duration(seconds)
        return f"Автоудаление сообщений: {duration}" if duration else "Автоудаление отключено"

    created = getattr(message, "forum_topic_created", None)
    if created is not None:
        name = _plain(getattr(created, "name", None), SERVICE_TITLE_LIMIT)
        return f"Создана тема: {name}" if name else "Создана тема"

    edited = getattr(message, "forum_topic_edited", None)
    if edited is not None:
        name = _plain(getattr(edited, "name", None), SERVICE_TITLE_LIMIT)
        return f"Тема изменена: {name}" if name else "Тема изменена"

    if getattr(message, "forum_topic_closed", None):
        return "Тема закрыта"
    if getattr(message, "forum_topic_reopened", None):
        return "Тема открыта"
    if getattr(message, "general_forum_topic_hidden", None):
        return "Основная тема скрыта"
    if getattr(message, "general_forum_topic_unhidden", None):
        return "Основная тема показана"

    if getattr(message, "video_chat_scheduled", None):
        return "Запланирован видеозвонок"
    if getattr(message, "video_chat_started", None):
        return "Начат видеозвонок"
    ended = getattr(message, "video_chat_ended", None)
    if ended is not None:
        duration = _duration(getattr(ended, "duration", 0))
        return f"Видеозвонок завершён: {duration}" if duration else "Видеозвонок завершён"
    if getattr(message, "video_chat_participants_invited", None):
        return "В видеозвонок приглашены участники"

    if getattr(message, "boost_added", None):
        return "Чат получил буст"
    if getattr(message, "chat_background_set", None):
        return "Фон чата изменён"

    shared = getattr(message, "chat_shared", None)
    if shared is not None:
        name = _plain(getattr(shared, "title", None), SERVICE_TITLE_LIMIT)
        return f"Чат передан в сервис: {name}" if name else "Чат передан в сервис"

    users = getattr(message, "users_shared", None)
    if users is not None:
        count = len(getattr(users, "users", None) or getattr(users, "user_ids", None) or ())
        return (
            f"Переданы данные пользователей: {count}" if count else "Переданы данные пользователей"
        )

    if getattr(message, "connected_website", None):
        return "Аккаунт подключён к сайту"
    if getattr(message, "write_access_allowed", None):
        return "Разрешена отправка сообщений"
    if getattr(message, "passport_data", None):
        return "Получены данные Telegram Passport"
    if getattr(message, "proximity_alert_triggered", None):
        return "Сработало оповещение о нахождении рядом"
    if getattr(message, "web_app_data", None):
        return "Данные из веб-приложения"

    if getattr(message, "giveaway_created", None):
        return "Создан розыгрыш"
    if getattr(message, "giveaway", None):
        return "Розыгрыш"
    if getattr(message, "giveaway_winners", None):
        return "Опубликованы победители розыгрыша"
    if getattr(message, "giveaway_completed", None):
        return "Розыгрыш завершён"

    owner = getattr(message, "chat_owner_changed", None)
    if owner is not None:
        new_owner = getattr(owner, "new_owner", None)
        if new_owner is not None:
            return f"Новый владелец чата: {_user_label(new_owner)}"
        return "Владелец чата изменён"
    if getattr(message, "chat_owner_left", None):
        return "Владелец чата покинул чат"

    if getattr(message, "checklist_tasks_done", None):
        return "Задачи чек-листа выполнены"
    if getattr(message, "checklist_tasks_added", None):
        return "В чек-лист добавлены задачи"

    if getattr(message, "poll_option_added", None):
        return "В опрос добавлен вариант"
    if getattr(message, "poll_option_deleted", None):
        return "Из опроса удалён вариант"

    if getattr(message, "managed_bot_created", None):
        return "Создан управляемый бот"
    if getattr(message, "paid_message_price_changed", None):
        return "Изменена цена платных сообщений"
    if getattr(message, "direct_message_price_changed", None):
        return "Изменена цена сообщений"
    if getattr(message, "suggested_post_approved", None):
        return "Предложенный пост одобрен"
    if getattr(message, "suggested_post_approval_failed", None):
        return "Не удалось одобрить предложенный пост"
    if getattr(message, "suggested_post_declined", None):
        return "Предложенный пост отклонён"
    if getattr(message, "suggested_post_paid", None):
        return "Предложенный пост оплачен"
    if getattr(message, "suggested_post_refunded", None):
        return "Возврат за предложенный пост"

    if getattr(message, "gift", None):
        return "Отправлен подарок"
    if getattr(message, "unique_gift", None):
        return "Отправлен уникальный подарок"
    if getattr(message, "gift_upgrade_sent", None):
        return "Подарок улучшен"

    return SERVICE_TEXT_FALLBACK if _is_service_event(message) else None


def feed_text(message: Message) -> tuple[str | None, bool]:
    """Текст карточки и признак, что это название типа, а не текст автора."""
    body = message_text(message)
    if body is not None and body.strip():
        return body, False
    field = _content_field(message)
    if field is None:
        return service_text(message), False
    label = CONTENT_LABELS[field]
    if field == "sticker":
        first = next(analyze(getattr(message.sticker, "emoji", None) or ""), None)
        if first is not None:
            return f"{label} {first.chars}", True
    return label, True


def author_of(message: Message | None) -> tuple[int | None, str | None]:
    """Автор сообщения: ``(user_id, username)``.

    Анонимный автор — это ``sender_chat`` (анонимный админ группы или пост
    канала), а не человек. Идентификатор канала и служебного бота не пишем:
    на сайте он выглядел бы участником.
    """
    if message is None or getattr(message, "sender_chat", None) is not None:
        return None, None
    user = getattr(message, "from_user", None)
    if user is None:
        return None, None
    return getattr(user, "id", None), getattr(user, "username", None)


def reply_author(message: Message) -> tuple[int | None, str | None]:
    """Автор сообщения, на которое отвечают; без ответа — ``(None, None)``."""
    return author_of(getattr(message, "reply_to_message", None))


def message_unix(message: Message, clock: Callable[[], float], *, edited: bool = False) -> int:
    """Время сообщения в unix-секундах; без даты — текущее время процесса."""
    moment = getattr(message, "edit_date" if edited else "date", None)
    if isinstance(moment, int) and moment > 0:
        return moment
    if isinstance(moment, datetime):
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return int(moment.timestamp())
    return int(clock())


class MediaTooLarge(Exception):
    """Поток байтов превысил допустимый размер; загрузку обрываем."""


class _BoundedBuffer(io.BytesIO):
    """Приёмник для ``Bot.download``: обрывает запись за пределом байтов.

    Заявленный Telegram ``file_size`` может быть неточным, поэтому предел
    держит сам приёмник, а не проверка метаданных.
    """

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = int(limit)

    def write(self, data: Any) -> int:
        size = len(data)
        if self.tell() + size > self.limit:
            raise MediaTooLarge(f"медиа больше {self.limit} байт")
        return super().write(data)


class FeedStore:
    """SQL над таблицами ленты. Своих транзакций не открывает."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def insert_metadata(
        self,
        *,
        chat_id: int,
        message_id: int,
        chat_title: str | None,
        user_id: int | None,
        username: str | None,
        created_at: int,
        text: str | None,
        reply_to_message_id: int | None,
        reply_to_user_id: int | None,
        reply_to_username: str | None,
        url: str | None,
        is_content_label: bool = False,
        via_bot_username: str | None = None,
        revision_key: str | None = None,
    ) -> tuple[int, int] | None:
        """Записать метаданные; вернуть ``(org_id, edit_id)`` (0 для оригинала).

        ``None`` означает «в ленту не попало»: чат не привязан к действующей
        организации, схемы ленты нет или сообщение уже записано.
        """
        try:
            async with self.conn.execute(
                INSERT_EDIT_SQL if revision_key is not None else INSERT_METADATA_SQL,
                (
                    int(chat_id),
                    int(message_id),
                    chat_title,
                    user_id,
                    username,
                    int(created_at),
                    text,
                    reply_to_message_id,
                    reply_to_user_id,
                    reply_to_username,
                    url,
                    int(is_content_label),
                    via_bot_username,
                    *((revision_key,) if revision_key is not None else ()),
                    int(chat_id),
                ),
            ) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                async with self.conn.execute(MARK_GROUP_SQL, (int(chat_id),)):
                    pass
        except BaseException:
            await _rollback_quietly(self.conn)
            raise
        await self.conn.commit()
        return (int(row[0]), int(row[1]) if revision_key is not None else 0) if row else None

    async def mark_group(self, chat_id: int) -> bool:
        """Отметить существующий чат как группу по событию Telegram.

        Повторный вызов — не ошибка: ``True`` означает «отметка есть», а не
        «строка вставлена сейчас».
        """
        cursor = await self.conn.execute(MARK_GROUP_SQL, (int(chat_id),))
        await cursor.close()
        async with self.conn.execute(
            "SELECT 1 FROM message_feed_groups WHERE platform = 'telegram' AND chat_id = ?",
            (int(chat_id),),
        ) as reader:
            row = await reader.fetchone()
        await self.conn.commit()
        return bool(row)

    async def attach_media(
        self,
        *,
        chat_id: int,
        message_id: int,
        org_id: int,
        blob: bytes,
        mime_type: str,
        extension: str | None = None,
        edit_id: int = 0,
    ) -> bool:
        """Вложить байты, если организация записи и чата не изменилась."""
        cursor = await self.conn.execute(
            ATTACH_EDIT_MEDIA_SQL if edit_id else ATTACH_MEDIA_SQL,
            (
                sqlite3.Binary(blob),
                mime_type,
                extension,
                int(chat_id),
                int(message_id),
                int(org_id),
                *((edit_id,) if edit_id else ()),
                int(chat_id),
                int(org_id),
            ),
        )
        saved = cursor.rowcount == 1
        await cursor.close()
        await self.conn.commit()
        return saved

    async def purge(self, *, cutoff: int) -> int:
        """Удалить записи старше ``cutoff``; сколько строк удалено."""
        deleted = 0
        for table in ("message_feed", "message_feed_edits"):
            while True:
                async with self.conn.execute(
                    f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} "
                    "WHERE created_at <= ? ORDER BY created_at, rowid LIMIT ?)",
                    (int(cutoff), PURGE_BATCH_SIZE),
                ) as cursor:
                    batch = cursor.rowcount
                await self.conn.commit()
                deleted += batch
                if batch < PURGE_BATCH_SIZE:
                    break
                await asyncio.sleep(0)
        return deleted


async def _rollback_quietly(conn: aiosqlite.Connection) -> None:
    try:
        await conn.rollback()
    except sqlite3.Error:  # pragma: no cover - откат после сетевой/дисковой ошибки
        logger.debug("feed: откат транзакции не удался")


def _schema_missing(exc: sqlite3.Error) -> bool:
    """Схема ленты не готова: нет таблицы или колонки (миграция ещё не применена)."""
    message = str(exc)
    return any(marker in message for marker in SCHEMA_MISSING_MARKERS)


def _report_db_error(exc: sqlite3.Error) -> bool:
    """Залогировать сбой БД; ``True``, если схема ленты ещё не готова."""
    if _schema_missing(exc):
        logger.info("feed: схема ленты не готова — захват выключен (%s)", exc)
        return True
    logger.warning("feed: операция с лентой не удалась: %s", exc)
    return False


class FeedCaptureService:
    """Захват сообщений в ленту: метаданные сразу, медиа — в фоне.

    Обработка апдейта не ждёт сеть: ``capture`` делает один атомарный INSERT и
    возвращается. Скачивание идёт отдельной задачей с пределом байтов,
    таймаутом и ограничением параллельности; ошибки скачивания ленту не
    ломают, просто у записи остаётся пустое медиа.
    """

    def __init__(
        self,
        conn: aiosqlite.Connection,
        *,
        bot: Any | None = None,
        clock: Callable[[], float] = time.time,
        max_media_bytes: int = MAX_MEDIA_BYTES,
        download_timeout: float = DOWNLOAD_TIMEOUT,
        concurrency: int = DOWNLOAD_CONCURRENCY,
        publisher: FeedPublisher | None = None,
    ) -> None:
        self.conn = conn
        self.bot = bot
        self.clock = clock
        self.max_media_bytes = int(max_media_bytes)
        self.download_timeout = float(download_timeout)
        self.store = FeedStore(conn)
        self.publisher = publisher
        self._slots = asyncio.Semaphore(max(1, int(concurrency)))
        self._pending: set[asyncio.Task[None]] = set()
        self._schema_missing_reported = False

    # -- захват ------------------------------------------------------------
    async def capture(
        self, message: Message, *, edited: bool = False, update_id: int | None = None
    ) -> bool:
        """Записать сообщение группы в ленту; ``True``, если строка появилась."""
        chat = message.chat
        if chat_type_of(chat) not in GROUP_TYPES:
            return False
        created_at = message_unix(message, self.clock, edited=edited)
        if created_at <= int(self.clock()) - RETENTION_SECONDS:
            return False
        media = media_of(message)
        reply = getattr(message, "reply_to_message", None)
        reply_user_id, reply_username = reply_author(message)
        user_id, username = author_of(message)
        text, is_content_label = feed_text(message)
        via_bot_username = getattr(getattr(message, "via_bot", None), "username", None)
        if not isinstance(via_bot_username, str) or not USERNAME_RE.fullmatch(via_bot_username):
            via_bot_username = None
        revision_key = None
        if edited:
            if update_id is not None:
                revision_key = f"update:{update_id}"
            else:
                content = (text, is_content_label, media, getattr(reply, "message_id", None))
                revision_key = f"content:{content!r}"
        try:
            entry = await self.store.insert_metadata(
                chat_id=chat.id,
                message_id=message.message_id,
                chat_title=getattr(chat, "title", None),
                user_id=user_id,
                username=username,
                created_at=created_at,
                text=text,
                reply_to_message_id=getattr(reply, "message_id", None),
                reply_to_user_id=reply_user_id,
                reply_to_username=reply_username,
                url=message_url(chat, message.message_id),
                is_content_label=is_content_label,
                via_bot_username=via_bot_username,
                revision_key=revision_key,
            )
        except sqlite3.Error as exc:
            self._note_db_error(exc)
            return False
        if entry is None:
            return False
        org_id, edit_id = entry
        if self.publisher is not None:
            self.publisher.publish(chat.id, org_id, message.message_id, edit_id)
        if media is not None:
            self._schedule_media(chat.id, message.message_id, org_id, media, edit_id)
        return True

    async def mark_group(self, chat_id: int) -> bool:
        """Отметить чат как группу (пустая группа без сообщений)."""
        try:
            return await self.store.mark_group(chat_id)
        except sqlite3.Error as exc:
            self._note_db_error(exc)
            return False

    # -- медиа -------------------------------------------------------------
    def _schedule_media(
        self, chat_id: int, message_id: int, org_id: int, media: FeedMedia, edit_id: int
    ) -> None:
        if self.bot is None:
            return
        if len(self._pending) >= MAX_PENDING_DOWNLOADS:
            return  # Метаданные сохранены; не копим бесконечную очередь вложений.
        if media.size is not None and media.size > self.max_media_bytes:
            logger.debug(
                "feed: вложение %s байт больше предела %s — не скачиваем",
                media.size,
                self.max_media_bytes,
            )
            return
        task = asyncio.create_task(self._fetch_media(chat_id, message_id, org_id, media, edit_id))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _fetch_media(
        self, chat_id: int, message_id: int, org_id: int, media: FeedMedia, edit_id: int
    ) -> None:
        async with self._slots:
            blob = await self._download(media)
            if not blob:
                return
            try:
                saved = await self.store.attach_media(
                    chat_id=chat_id,
                    message_id=message_id,
                    org_id=org_id,
                    blob=blob,
                    mime_type=media.mime_type,
                    extension=media.extension,
                    edit_id=edit_id,
                )
                if saved and self.publisher is not None:
                    self.publisher.publish(chat_id, org_id, message_id, edit_id)
            except sqlite3.Error as exc:
                self._note_db_error(exc)

    async def _download(self, media: FeedMedia) -> bytes | None:
        buffer = _BoundedBuffer(self.max_media_bytes)
        try:
            await asyncio.wait_for(
                self.bot.download(media.file_id, destination=buffer),
                timeout=self.download_timeout,
            )
        except MediaTooLarge:
            logger.warning("feed: вложение превысило %s байт, отклонено", self.max_media_bytes)
            return None
        except asyncio.TimeoutError:
            logger.warning("feed: загрузка вложения не уложилась в таймаут")
            return None
        except Exception:
            # Сеть, права, удалённый файл: лента остаётся без медиа.
            # Исключение HTTP-клиента может содержать URL с токеном Telegram.
            logger.warning("feed: не удалось скачать вложение")
            return None
        return buffer.getvalue() or None

    # -- обслуживание ------------------------------------------------------
    async def purge(self, *, now: int | None = None) -> int:
        """Удалить просроченные записи; без таблицы — просто 0."""
        return await purge_feed(self.conn, now=now, clock=self.clock)

    async def wait_idle(self) -> None:
        """Дождаться фоновых загрузок (нужно тестам и аккуратному shutdown)."""
        while self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)

    async def close(self) -> None:
        """Отменить незавершённые загрузки, не дожидаясь сети."""
        for task in tuple(self._pending):
            task.cancel()
        if self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
        self._pending.clear()
        if self.publisher is not None:
            await self.publisher.close()

    def _note_db_error(self, exc: sqlite3.Error) -> None:
        if _schema_missing(exc):
            if not self._schema_missing_reported:
                self._schema_missing_reported = True
                logger.info(
                    "feed: схема message_feed не готова — захват ленты выключен до миграции"
                )
            return
        logger.warning("feed: операция с лентой не удалась: %s", exc)


async def mark_feed_group(conn: aiosqlite.Connection, chat_id: int) -> bool:
    """Отметить чат как группу для сайта; ошибки БД не выходят наружу.

    Вызывается при событии членства, чтобы после привязки к организации в
    ленте появились и пустые группы. Схему PG не трогает: там нет ``conn``.
    """
    try:
        return await FeedStore(conn).mark_group(chat_id)
    except sqlite3.Error as exc:
        _report_db_error(exc)
        return False


async def purge_feed(
    conn: aiosqlite.Connection,
    *,
    now: int | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    """Удалить записи ленты старше :data:`RETENTION_SECONDS`."""
    moment = int(clock()) if now is None else int(now)
    try:
        return await FeedStore(conn).purge(cutoff=moment - RETENTION_SECONDS)
    except sqlite3.Error as exc:
        _report_db_error(exc)
        return 0


__all__ = [
    "DOWNLOAD_CONCURRENCY",
    "DOWNLOAD_TIMEOUT",
    "FALLBACK_MIME",
    "FeedCaptureService",
    "FeedMedia",
    "FeedStore",
    "GROUP_TYPES",
    "MAX_MEDIA_BYTES",
    "MediaTooLarge",
    "RETENTION_SECONDS",
    "SAFE_MIME_TYPES",
    "SCHEMA_MISSING_MARKERS",
    "SERVICE_EVENT_FIELDS",
    "SERVICE_NAME_LIMIT",
    "SERVICE_TEXT_FALLBACK",
    "SERVICE_TITLE_LIMIT",
    "author_of",
    "chat_type_of",
    "feed_text",
    "mark_feed_group",
    "media_of",
    "message_text",
    "message_unix",
    "message_url",
    "purge_feed",
    "reply_author",
    "safe_mime_type",
    "service_text",
]
