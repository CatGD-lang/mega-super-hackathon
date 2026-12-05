"""Базовые команды: /start, /help, /ping, /id, /health, /mode, /check, /stats, /wl."""

from __future__ import annotations

import time

import aiosqlite
from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import Message

from app import __version__
from app.analysis.lists import load_link_lists
from app.analysis.rules import load_ruleset
from app.db.repositories import Repositories
from app.filters.roles import is_chat_admin
from app.middlewares.throttle import ThrottleMiddleware
from app.services.moderation import ModerationService
from app.services.strikes import format_duration
from app.texts import ru

MODES = frozenset({"off", "review", "auto"})
LASTLOG_DEFAULT = 5
LASTLOG_MAX = 20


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
    router.message.register(cmd_settings, Command("settings"))
    router.message.register(cmd_threshold, Command("threshold"))
    router.message.register(cmd_lastlog, Command("lastlog"))
    router.message.register(cmd_diag, Command("diag"))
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


async def cmd_settings(
    message: Message,
    bot: Bot,
    repos: Repositories,
) -> None:
    """Показать все настройки текущего чата одним сообщением."""
    if not await _require_admin(message, bot):
        return
    if message.chat.type == "private":
        await message.answer(ru.GROUP_ONLY)
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    whitelisted = await repos.whitelist.list(chat.chat_id)
    await message.answer(
        ru.SETTINGS.format(
            mode=chat.mode,
            review=chat.review_threshold,
            block=chat.block_threshold,
            max_warnings=chat.max_warnings,
            mute=format_duration(chat.mute_duration),
            ban=format_duration(chat.ban_duration),
            first=chat.first_message_action,
            edit=chat.edit_policy,
            log=chat.log_channel_id if chat.log_channel_id is not None else "—",
            whitelisted=len(whitelisted),
        )
    )


async def cmd_threshold(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
) -> None:
    """Показать или изменить пороги review/block текущего чата."""
    if not await _require_admin(message, bot):
        return
    if message.chat.type == "private":
        await message.answer(ru.GROUP_ONLY)
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    parts = (command.args or "").split()
    if not parts:
        await message.answer(
            ru.THRESHOLD_CURRENT.format(
                review=chat.review_threshold,
                block=chat.block_threshold,
            )
        )
        return
    if len(parts) != 2:
        await message.answer(ru.THRESHOLD_USAGE)
        return

    try:
        review, block = int(parts[0]), int(parts[1])
    except ValueError:
        await message.answer(ru.THRESHOLD_USAGE)
        return
    if not 0 <= review < block <= 100:
        await message.answer(ru.THRESHOLD_INVALID)
        return

    await repos.chats.update(
        chat.chat_id,
        review_threshold=review,
        block_threshold=block,
    )
    await message.answer(ru.THRESHOLD_SET.format(review=review, block=block))


async def cmd_lastlog(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
) -> None:
    """Последние события модерации текущего чата."""
    if not await _require_admin(message, bot):
        return

    raw = (command.args or "").strip()
    if raw and not raw.isdigit():
        await message.answer(ru.LASTLOG_USAGE)
        return
    limit = max(1, min(int(raw), LASTLOG_MAX)) if raw else LASTLOG_DEFAULT

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    events = await repos.events.recent(chat_id=chat.chat_id, limit=limit)
    if not events:
        await message.answer(ru.LASTLOG_EMPTY)
        return

    lines = "\n".join(
        ru.LASTLOG_ENTRY.format(
            event_id=event.id,
            time=time.strftime("%d.%m %H:%M", time.localtime(event.created_at)),
            verdict=event.verdict,
            score=event.score,
            rule_id=event.rule_id or "—",
            action=event.action,
        )
        for event in events
    )
    await message.answer(ru.LASTLOG.format(events=lines))


async def cmd_diag(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection,
    repos: Repositories,
) -> None:
    """Диагностика: БД, правила, списки и права бота в чате."""
    if not await _require_admin(message, bot):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    try:
        async with db.execute("SELECT COUNT(*) AS n FROM chats") as cur:
            chats = int((await cur.fetchone())["n"])
        async with db.execute("SELECT COUNT(*) AS n FROM events") as cur:
            events = int((await cur.fetchone())["n"])
        async with db.execute(
            """
            SELECT COUNT(*) AS n FROM warnings
            WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)
            """,
            (int(time.time()),),
        ) as cur:
            warnings = int((await cur.fetchone())["n"])
    except Exception:
        await message.answer(ru.DIAG_FAIL)
        return

    rules = len(load_ruleset().select())
    domains = len(load_link_lists().deny_domains)
    status, can_delete, can_restrict = await _bot_rights(bot, chat.chat_id)

    await message.answer(
        ru.DIAG.format(
            version=__version__,
            db="ok",
            chats=chats,
            events=events,
            warnings=warnings,
            rules=rules,
            domains=domains,
            bot_status=status,
            can_delete=_yes_no(can_delete),
            can_restrict=_yes_no(can_restrict),
        )
    )
    if status not in {"administrator", "creator"}:
        await message.answer(ru.DIAG_BOT_MISSING)


async def _bot_rights(bot: Bot, chat_id: int) -> tuple[str, bool, bool]:
    """Статус бота в чате и ключевые права для модерации."""
    try:
        member = await bot.get_chat_member(chat_id, bot.id)
    except TelegramAPIError:
        return "unknown", False, False

    raw_status = getattr(member, "status", "unknown")
    status = str(getattr(raw_status, "value", raw_status))
    owner = status == "creator"
    can_delete = owner or bool(getattr(member, "can_delete_messages", False))
    can_restrict = owner or bool(getattr(member, "can_restrict_members", False))
    return status, can_delete, can_restrict


def _yes_no(value: bool) -> str:
    return "да" if value else "нет"
