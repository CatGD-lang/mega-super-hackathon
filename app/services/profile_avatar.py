"""Бот обновляет кеш фото; сайт читает его без доступа к токену Telegram."""

from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import aiosqlite
    from aiogram import Bot

logger = logging.getLogger(__name__)

AVATAR_URL = "/api/auth/avatar"
REFRESH_SECONDS = 30 * 60
MAX_AGE_SECONDS = 2 * REFRESH_SECONDS
MAX_AVATAR_BYTES = 128 * 1024
TELEGRAM_TIMEOUT = 5.0
BATCH_SIZE = 8
POLL_SECONDS = 30


class _PhotoBuffer(io.BytesIO):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_AVATAR_BYTES:
            raise ValueError("avatar exceeds size limit")
        return super().write(data)


async def _telegram_photo(bot: Bot, telegram_id: int) -> bytes | None:
    # getChat отдаёт текущее фото, доступное боту по правилам Telegram,
    # а не историю фотографий. Смотрим только личный профиль по точному ID.
    chat = await bot.get_chat(telegram_id)
    if chat.id != telegram_id or chat.type != "private" or chat.photo is None:
        return None
    with _PhotoBuffer() as buffer:
        await bot.download(chat.photo.small_file_id, destination=buffer)
        photo = buffer.getvalue()
    # Telegram ChatPhoto — JPEG; произвольные файлы в этот кеш не принимаем.
    return photo if photo.startswith(b"\xff\xd8\xff") and photo.endswith(b"\xff\xd9") else None


async def refresh_avatars(bot: Bot, conn: aiosqlite.Connection) -> None:
    """Одна небольшая порция аккаунтов, которые запускали бота в личке."""
    async with conn.execute(
        """
        SELECT a.telegram_id
          FROM portal_accounts a
          JOIN portal_profiles p ON p.platform = a.platform AND p.telegram_id = a.telegram_id
          LEFT JOIN portal_avatars v ON v.platform = a.platform AND v.telegram_id = a.telegram_id
         WHERE a.platform = 'telegram' AND (v.checked_at IS NULL OR v.checked_at <= ?)
         ORDER BY v.checked_at, a.telegram_id
         LIMIT ?
        """,
        (int(time.time()) - REFRESH_SECONDS, BATCH_SIZE),
    ) as cursor:
        due = await cursor.fetchall()

    for (telegram_id,) in due:
        try:
            photo = await asyncio.wait_for(_telegram_photo(bot, telegram_id), TELEGRAM_TIMEOUT)
        except Exception:
            # URL ошибки скачивания может содержать токен бота. Не логируем его.
            logger.debug("portal: Telegram не подтвердил фото профиля")
            photo = None
        async with conn.execute(
            """
            INSERT INTO portal_avatars(platform, telegram_id, photo, checked_at)
            SELECT platform, telegram_id, ?, ? FROM portal_accounts
            WHERE platform = 'telegram' AND telegram_id = ?
            ON CONFLICT(platform, telegram_id) DO UPDATE SET
                photo = excluded.photo, checked_at = excluded.checked_at
            """,
            (photo, int(time.time()), telegram_id),
        ):
            pass
        await conn.commit()


async def cached_avatar(
    conn: aiosqlite.Connection, telegram_id: int, *, metadata_only: bool = False,
) -> bytes | bool | None:
    # В /auth/me проверяем наличие, не загружая BLOB на каждом переходе.
    column = "1" if metadata_only else "photo"
    try:
        async with conn.execute(
            f"SELECT {column} FROM portal_avatars "
            "WHERE platform = 'telegram' AND telegram_id = ? "
            "AND photo IS NOT NULL AND checked_at > ?",
            (telegram_id, int(time.time()) - MAX_AGE_SECONDS),
        ) as cursor:
            row = await cursor.fetchone()
    except sqlite3.OperationalError as exc:
        # Старый бот ещё не применил миграцию — шапка всё равно работает.
        if str(exc) not in ("no such table: portal_avatars", "no such column: platform"):
            raise
        return None
    return None if row is None else (True if metadata_only else bytes(row[0]))
