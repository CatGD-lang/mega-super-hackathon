"""Рейтинг нарушений: локальный и общий по подтверждённым санкциям."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

import aiosqlite
from aiogram import Bot
from aiogram.types import User

from app.services.manual import Target

logger = logging.getLogger(__name__)
BASE_POINTS = {"warn": 3, "kick": 3, "mute": 10, "ban": 24}
FREQUENCY_WINDOW = 30 * 24 * 60 * 60
MAX_BONUS_COUNT = 4
MAX_RATING = 100


@dataclass(frozen=True, slots=True)
class Sanction:
    kind: str
    created_at: int
    until: int | None
    revoked_at: int | None

    def retained_fraction(self) -> float:
        if self.revoked_at is None:
            return 1.0
        if self.kind in {"warn", "kick"} or self.until is None:
            return 0.5
        duration = self.until - self.created_at
        if duration <= 0:
            return 1.0
        return min(1.0, max(0.0, (self.revoked_at - self.created_at) / duration))


def score(history: Iterable[Sanction]) -> float:
    """История в порядке выдачи. Снятие меняет только баллы самой санкции."""
    recent: deque[int] = deque(maxlen=MAX_BONUS_COUNT)
    total = 0.0
    for sanction in history:
        while recent and recent[0] <= sanction.created_at - FREQUENCY_WINDOW:
            recent.popleft()
        awarded = BASE_POINTS[sanction.kind] * (1 + len(recent) / MAX_BONUS_COUNT)
        total += awarded * sanction.retained_fraction()
        if total >= MAX_RATING:
            return float(MAX_RATING)
        recent.append(sanction.created_at)
    return round(total, 2)


@dataclass(frozen=True, slots=True)
class Rating:
    local: float
    overall: float


@dataclass(frozen=True, slots=True)
class RatingSettings:
    lookup: bool = True
    join: bool = False


class RatingService:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    async def get(self, chat_id: int, telegram_id: int) -> Rating:
        # Сейчас punishments — только Telegram. При подключении ВК выбирать
        # истории по паре (платформа, ID), объединяя их только через проверенную
        # привязку аккаунтов. Совпадение ID или ника не означает, что это один человек.
        async with self.conn.execute(
            """SELECT chat_id, kind, created_at, until, revoked_at FROM punishments
               WHERE user_id = ? ORDER BY created_at, id""",
            (telegram_id,),
        ) as cur:
            history = await cur.fetchall()
        return Rating(
            local=score(Sanction(*row[1:]) for row in history if row[0] == chat_id),
            overall=score(Sanction(*row[1:]) for row in history),
        )

    async def settings(self, chat_id: int) -> RatingSettings:
        async with self.conn.execute(
            "SELECT lookup_enabled, join_enabled FROM rating_settings WHERE chat_id = ?",
            (chat_id,),
        ) as cur:
            row = await cur.fetchone()
        return RatingSettings(bool(row[0]), bool(row[1])) if row else RatingSettings()

    async def configure(
        self, chat_id: int, feature: Literal["lookup", "join"], enabled: bool
    ) -> None:
        column = {"lookup": "lookup_enabled", "join": "join_enabled"}[feature]
        await self.conn.execute(
            f"""INSERT INTO rating_settings(chat_id, {column}) VALUES (?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET {column} = excluded.{column}""",
            (chat_id, int(enabled)),
        )
        await self.conn.commit()

    async def claim_first_join(self, chat_id: int, user_id: int) -> bool:
        # chat_member и new_chat_members могут прийти на одно вступление.
        # Запоминаем его даже при выключенном показе, чтобы не объявлять rejoin.
        async with self.conn.execute(
            "INSERT OR IGNORE INTO rating_first_joins(chat_id, user_id) VALUES (?, ?)",
            (chat_id, user_id),
        ) as cur:
            inserted = cur.rowcount == 1
        await self.conn.commit()
        return inserted


def render(target: Target, rating: Rating) -> str:
    return (
        f"📊 <b>Рейтинг нарушений:</b> {target.mention}\n\n"
        f"В этом чате: <b>{rating.local:g}/100</b>\n"
        f"Общий: <b>{rating.overall:g}/100</b>\n\n"
        "Чем выше балл, тем больше вес выданных наказаний."
    )


async def on_join(conn: aiosqlite.Connection, bot: Bot, chat_id: int, user: User) -> None:
    if user.is_bot:
        return
    service = RatingService(conn)
    try:
        if not await service.claim_first_join(chat_id, user.id):
            return
        if not (await service.settings(chat_id)).join:
            return
        target = Target(user.id, user.username, user.full_name)
        rating = await service.get(chat_id, user.id)
        await bot.send_message(chat_id, render(target, rating), disable_notification=True)
    except Exception:
        logger.exception("не удалось обработать рейтинг при вступлении в чате %s", chat_id)
