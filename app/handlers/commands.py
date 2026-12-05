"""Базовые команды: /start, /help, /ping, /id, /health, /mode, /check, /stats, /wl."""

from __future__ import annotations

import time

import aiosqlite
from aiogram import Bot, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message

from app import __version__
from app.db.repositories import Repositories
from app.filters.roles import is_chat_admin
from app.middlewares.throttle import ThrottleMiddleware
from app.services.moderation import ModerationService
from app.texts import ru

MODES = frozenset({"off", "review", "auto"})


def build_router() -> Router:
    """Новый роутер на каждую сборку приложения (удобно для тестов)."""
    router = Router(name="commands")
    # Антифлуд только для команд: модерация сообщений не должна
    # пропускать обновления, иначе флуд обойдёт фильтр.
    router.message.outer_middleware(ThrottleMiddleware())
    router.message.register(cmd_start, CommandStart())
    router.message.register(cmd_help, Command("help"))
    router.message.register(cmd_ping, Command("ping"))
    router.message.register(cmd_id, Command("id"))
    router.message.register(cmd_health, Command("health"))
    router.message.register(cmd_mode, Command("mode"))
    router.message.register(cmd_check, Command("check"))
    router.message.register(cmd_stats, Command("stats"))
    router.message.register(cmd_wl, Command("wl"))
    return router


async def _require_admin(message: Message, bot: Bot) -> bool:
    """Проверить права; в личке команда доступна самому пользователю."""
    if message.chat.type == "private":
        return True
    user = message.from_user
    if user is not None and await is_chat_admin(bot, message.chat.id, user.id):
        return True
    await message.answer(ru.ADMIN_ONLY)
    return False


async def cmd_start(message: Message) -> None:
    await message.answer(ru.START.format(version=__version__))


async def cmd_help(message: Message) -> None:
    await message.answer(ru.HELP)


async def cmd_ping(message: Message) -> None:
    await message.answer(ru.PONG)


async def cmd_id(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else "—"
    await message.answer(
        ru.ID.format(
            chat_id=message.chat.id,
            chat_type=message.chat.type,
            user_id=user_id,
        )
    )


async def cmd_health(
    message: Message,
    db: aiosqlite.Connection,
) -> None:
    try:
        async with db.execute("SELECT COUNT(*) AS n FROM chats") as cur:
            chats = (await cur.fetchone())["n"]
        async with db.execute("SELECT COUNT(*) AS n FROM events") as cur:
            events = (await cur.fetchone())["n"]
    except Exception:
        await message.answer(ru.HEALTH_FAIL)
        return

    await message.answer(
        ru.HEALTH.format(
            version=__version__,
            chats=chats,
            events=events,
        )
    )


async def cmd_mode(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
) -> None:
    """Показать или переключить режим модерации текущего чата."""
    if not await _require_admin(message, bot):
        return
    if message.chat.type == "private":
        await message.answer(ru.GROUP_ONLY)
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    requested = (command.args or "").strip().lower()
    if not requested:
        await message.answer(
            ru.MODE_CURRENT.format(
                mode=chat.mode,
                review=chat.review_threshold,
                block=chat.block_threshold,
            )
        )
        return
    if requested not in MODES:
        await message.answer(ru.MODE_INVALID.format(mode=requested))
        return

    if requested != chat.mode:
        await repos.chats.update(chat.chat_id, mode=requested)
    await message.answer(ru.MODE_SET.format(old=chat.mode, new=requested))


async def cmd_check(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: ModerationService,
) -> None:
    """Показать вердикт по тексту, не удаляя и не наказывая."""
    if not await _require_admin(message, bot):
        return

    text = (command.args or "").strip()
    if not text:
        await message.answer(ru.CHECK_USAGE)
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    verdict = await moderation.preview(text, chat=chat)
    categories = ", ".join(category.value for category in verdict.categories) or "—"
    rules = "\n".join(
        ru.CHECK_RULE.format(rule_id=finding.rule_id, title=finding.title, score=finding.score)
        for finding in verdict.findings
    )
    await message.answer(
        ru.CHECK_RESULT.format(
            action=verdict.action.value,
            score=verdict.score,
            categories=categories,
            rules=rules or ru.CHECK_EMPTY_RULES,
        )
    )


async def cmd_stats(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection,
    repos: Repositories,
) -> None:
    """Короткая статистика по событиям и варнам текущего чата."""
    if not await _require_admin(message, bot):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    try:
        async with db.execute(
            "SELECT verdict, COUNT(*) AS n FROM events WHERE chat_id = ? GROUP BY verdict",
            (message.chat.id,),
        ) as cur:
            verdict_rows = await cur.fetchall()
        async with db.execute(
            """
            SELECT COUNT(*) AS n FROM warnings
            WHERE chat_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (message.chat.id, int(time.time())),
        ) as cur:
            warnings_row = await cur.fetchone()
        async with db.execute(
            """
            SELECT rule_id, COUNT(*) AS n FROM events
            WHERE chat_id = ? AND rule_id IS NOT NULL
            GROUP BY rule_id ORDER BY n DESC, rule_id LIMIT 3
            """,
            (message.chat.id,),
        ) as cur:
            rule_rows = await cur.fetchall()
    except Exception:
        await message.answer(ru.STATS_FAIL)
        return

    counts = {row["verdict"]: int(row["n"]) for row in verdict_rows}
    total = sum(counts.values())
    rules = "\n".join(
        ru.STATS_RULE.format(rule_id=row["rule_id"], count=row["n"]) for row in rule_rows
    )
    await message.answer(
        ru.STATS.format(
            mode=chat.mode,
            total=total,
            allow=counts.get("allow", 0),
            review=counts.get("review", 0),
            block=counts.get("block", 0),
            warnings=int(warnings_row["n"]) if warnings_row else 0,
            rules=rules or "—",
        )
    )


def _whitelist_target(message: Message, args: str) -> int | None:
    """Кого добавить/убрать: автор сообщения в ответе или явный user_id."""
    reply = message.reply_to_message
    if reply is not None and reply.from_user is not None:
        return reply.from_user.id

    token = args.strip().split(maxsplit=1)[0] if args.strip() else ""
    if token.lstrip("-").isdigit():
        return int(token)
    return None


async def cmd_wl(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
) -> None:
    """Белый список пользователей чата: показать, добавить, убрать.

    Пользователи из белого списка пропускаются сервисом модерации
    целиком: ни находок, ни наказаний, ни событий.
    """
    if not await _require_admin(message, bot):
        return
    if message.chat.type == "private":
        await message.answer(ru.GROUP_ONLY)
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    parts = (command.args or "").strip().split(maxsplit=1)
    action = parts[0].lower() if parts else "list"
    rest = parts[1] if len(parts) > 1 else ""

    if action == "list":
        entries = await repos.whitelist.list(chat.chat_id)
        if not entries:
            await message.answer(ru.WL_EMPTY)
            return
        users = "\n".join(ru.WL_ENTRY.format(user_id=entry.user_id) for entry in entries)
        await message.answer(ru.WL_LIST.format(count=len(entries), users=users))
        return

    if action not in {"add", "remove"}:
        await message.answer(ru.WL_USAGE)
        return

    target = _whitelist_target(message, rest)
    if target is None:
        await message.answer(ru.WL_BAD_TARGET)
        return

    if action == "add":
        added = await repos.whitelist.add(
            chat.chat_id,
            target,
            added_by=message.from_user.id if message.from_user else None,
            reason="manual",
        )
        template = ru.WL_ADDED if added else ru.WL_EXISTS
        await message.answer(template.format(user_id=target))
        return

    removed = await repos.whitelist.remove(chat.chat_id, target)
    template = ru.WL_REMOVED if removed else ru.WL_NOT_FOUND
    await message.answer(template.format(user_id=target))
