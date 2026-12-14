"""Команды бота: хендлеры реестра ``app.commands`` (/start, /help, /mode, /check и др.)."""

from __future__ import annotations

import asyncio
import importlib
import logging
import pkgutil
import sqlite3
import time
from html import escape

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

import app.handlers as _handlers_pkg
from app import __version__
from app.analysis.lists import load_link_lists
from app.analysis.rules import load_ruleset
from app.commands import Access, bind_commands, get_spec, handler, render_help
from app.db.contract.protocol import PortalStore
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed
from app.handlers import portal as portal_flow

# Импорт регистрирует хендлеры в реестре: extras (стоп-слова, иммунитет, журнал,
# правила, /me), manual (ручная модерация), pins (закрепы и настройки варнов).
from app.middlewares.command_gate import CommandGate
from app.services import branding
from app.services.moderation import ModerationService
from app.services.strikes import format_duration
from app.services.warn_settings import describe_chat_limit
from app.texts import ru
from app.utils.duration import DurationError, parse_duration
from app.utils.settings import DEFAULT_SITE_URL, Settings

# Модули с @handler(...) подключаются автоматически: достаточно положить файл в app/handlers.
_NOT_COMMAND_MODULES = frozenset(
    {
        "commands",
        "admin",
        "errors",
        "membership",
        "members",
        "moderation",
        "portal",
        "__init__",
    }
)
for _module in pkgutil.iter_modules(_handlers_pkg.__path__):
    if _module.name in _NOT_COMMAND_MODULES:
        continue
    try:
        importlib.import_module(f"{_handlers_pkg.__name__}.{_module.name}")
    except Exception:  # noqa: BLE001 - сломанный модуль не должен ронять бота
        logging.getLogger(__name__).exception("модуль команд %s не загружен", _module.name)

MODES = frozenset({"off", "review", "auto"})
BRANDING_OWNER_ID = 7715905271
LASTLOG_DEFAULT = 5
LASTLOG_MAX = 20
# «Нет срока»: 0 секунд в колонке mute_duration/ban_duration значит бессрочно.
OFF_DURATIONS = frozenset({"0", "off", "нет", "бессрочно", "навсегда"})
# Синонимы политики правок: латиница как в БД плюс привычные русские слова.
EDIT_POLICIES = {
    "ignore": "ignore",
    "игнор": "ignore",
    "не проверять": "ignore",
    "reanalyze": "reanalyze",
    "проверять": "reanalyze",
    "delete": "delete",
    "удалять": "delete",
}


def build_router() -> Router:
    """Новый роутер на каждую сборку приложения (удобно для тестов).

    Публичные хендлеры вешаются из реестра (``bind_commands``). Шлюз команд —
    inner-middleware: он видит лишь распознанные команды, поэтому обычный
    текст и неизвестные команды без задержек и ответов уходят в модерацию.
    """
    router = Router(name="commands")
    router.message.middleware(CommandGate())
    rename_lock = asyncio.Lock()

    async def change_name(
        message: Message, bot: Bot, command: CommandObject, db: aiosqlite.Connection | None = None
    ) -> None:
        async with rename_lock:
            await cmd_change_name(message, bot, command, db)

    router.message.register(
        change_name, F.chat.type == "private", F.from_user.id == BRANDING_OWNER_ID,
        Command("change_name"),
    )
    bind_commands(router)
    return router


async def _allowed(message: Message, bot: Bot, name: str, access: Access | None) -> bool:
    """Права на команду ``name``: через диспетчер ``access`` даёт шлюз, в тестах считаем сами."""
    return await ensure_allowed(message, bot, get_spec(name), access)


@handler("start")
async def cmd_start(
    message: Message,
    app_settings: Settings | None = None,
    portal_store: PortalStore | None = None,
    db: aiosqlite.Connection | None = None,
) -> None:
    project_name = escape(await branding.project_name(db))
    if message.chat.type == "private":
        user_id = message.from_user.id if message.from_user else "—"
        await _remember_profile(message, portal_store)
        site_url = app_settings.site_url if app_settings is not None else DEFAULT_SITE_URL
        await message.answer(
            ru.PORTAL_START.format(
                project_name=project_name, version=__version__, user_id=user_id, site_url=site_url
            ),
            reply_markup=portal_flow.start_keyboard(),
        )
        return
    await message.answer(ru.START.format(project_name=project_name, version=__version__))


async def cmd_change_name(
    message: Message, bot: Bot, command: CommandObject, db: aiosqlite.Connection | None = None
) -> None:
    if (
        message.chat.type != "private"
        or getattr(message.from_user, "id", None) != BRANDING_OWNER_ID
    ):
        return
    try:
        name = branding.normalize_name(command.args or "")
    except ValueError:
        await message.answer(ru.BRANDING_USAGE)
        return
    if db is None:
        await message.answer(ru.BRANDING_UNAVAILABLE)
        return

    try:
        await branding.rename_project(db, name)
    except sqlite3.Error:
        logging.getLogger(__name__).exception("Не удалось сохранить название проекта")
        await message.answer(ru.BRANDING_UNAVAILABLE)
        return
    try:
        updated = await bot.set_my_name(name=name)
    except (TelegramAPIError, TimeoutError):
        logging.getLogger(__name__).warning("Telegram не подтвердил смену имени бота")
        updated = False
    reply = ru.BRANDING_CHANGED.format(name=escape(name))
    if not updated:
        reply += ru.BRANDING_TELEGRAM_PENDING
    await message.answer(reply)


async def _remember_profile(message: Message, portal_store: PortalStore | None) -> None:
    """Сохранить first_name/last_name из доверенного Telegram update.

    Сбой БД не должен ломать /start: имя — украшение панели, а не вход.
    """
    user = message.from_user
    if user is None or portal_store is None:
        return
    try:
        await portal_store.touch_profile(
            user.id, first_name=user.first_name, last_name=user.last_name
        )
    except Exception:  # noqa: BLE001 - /start обязан ответить даже при сбое БД
        logging.getLogger(__name__).exception("portal: не удалось сохранить имя %s", user.id)


@handler("help")
async def cmd_help(message: Message, access: Access = Access.ALL) -> None:
    """Справка по уровню автора: участник, сотрудник или админ."""
    await message.answer(render_help(access, chat_type=message.chat.type))


@handler("ping")
async def cmd_ping(message: Message) -> None:
    await message.answer(ru.PONG)


@handler("id")
async def cmd_id(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else "—"
    await message.answer(
        ru.ID.format(
            chat_id=message.chat.id,
            chat_type=message.chat.type,
            user_id=user_id,
        )
    )


@handler("health")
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


@handler("mode")
async def cmd_mode(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или переключить режим модерации текущего чата."""
    if not await _allowed(message, bot, "mode", access):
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


async def _switch_mode(
    message: Message,
    bot: Bot,
    repos: Repositories,
    access: Access | None,
    *,
    name: str,
    target: str,
    done: str,
) -> None:
    """Общая часть /on и /off: синонимы /mode review и /mode off."""
    if not await _allowed(message, bot, name, access):
        return
    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    if chat.mode == target:
        await message.answer(ru.MODE_SAME.format(mode=target))
        return
    await repos.chats.update(chat.chat_id, mode=target)
    await message.answer(done)


@handler("on")
async def cmd_on(
    message: Message,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Включить модерацию: то же, что ``/mode review``."""
    await _switch_mode(message, bot, repos, access, name="on", target="review", done=ru.MODE_ON)


@handler("off")
async def cmd_off(
    message: Message,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Выключить модерацию: то же, что ``/mode off``."""
    await _switch_mode(message, bot, repos, access, name="off", target="off", done=ru.MODE_OFF)


@handler("check")
async def cmd_check(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    moderation: ModerationService,
    access: Access | None = None,
) -> None:
    """Показать вердикт по тексту, не удаляя и не наказывая."""
    if not await _allowed(message, bot, "check", access):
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


@handler("stats")
async def cmd_stats(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Короткая статистика по событиям и варнам текущего чата."""
    if not await _allowed(message, bot, "stats", access):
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


@handler("wl")
async def cmd_wl(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Белый список пользователей чата: показать, добавить, убрать.

    Пользователи из белого списка пропускаются сервисом модерации
    целиком: ни находок, ни наказаний, ни событий.
    """
    if not await _allowed(message, bot, "wl", access):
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


@handler("settings")
async def cmd_settings(
    message: Message,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать все настройки текущего чата одним сообщением."""
    if not await _allowed(message, bot, "settings", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    whitelisted = await repos.whitelist.list(chat.chat_id)
    await message.answer(
        ru.SETTINGS.format(
            mode=chat.mode,
            review=chat.review_threshold,
            block=chat.block_threshold,
            max_warnings=chat.max_warnings,
            limit_action=describe_chat_limit(chat),
            mute=format_duration(chat.mute_duration),
            ban=format_duration(chat.ban_duration),
            first=chat.first_message_action,
            edit=chat.edit_policy,
            log=chat.log_channel_id if chat.log_channel_id is not None else "—",
            whitelisted=len(whitelisted),
        )
    )


@handler("threshold")
async def cmd_threshold(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или изменить пороги review/block текущего чата."""
    if not await _allowed(message, bot, "threshold", access):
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


def _parse_off_duration(raw: str) -> int | None:
    """Срок в секундах; ``0``/``off`` — бессрочно; ``None`` — не разобрали."""
    value = raw.strip().lower()
    if value in OFF_DURATIONS:
        return 0
    try:
        return parse_duration(value)
    except DurationError:
        return None


async def _set_default_duration(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None,
    *,
    name: str,
    field: str,
    current: str,
    updated: str,
) -> None:
    """Общий сценарий ``/muteduration`` и ``/banduration``: показать или задать срок."""
    if not await _allowed(message, bot, name, access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    raw = (command.args or "").strip()
    if not raw:
        await message.answer(current.format(duration=format_duration(getattr(chat, field))))
        return

    seconds = _parse_off_duration(raw)
    if seconds is None:
        await message.answer(ru.DURATION_USAGE)
        return

    changed = await repos.chats.update(chat.chat_id, **{field: seconds}) or chat
    await message.answer(updated.format(duration=format_duration(getattr(changed, field))))


@handler("muteduration")
async def cmd_muteduration(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или изменить срок мута по умолчанию."""
    await _set_default_duration(
        message,
        command,
        bot,
        repos,
        access,
        name="muteduration",
        field="mute_duration",
        current=ru.MUTEDURATION_CURRENT,
        updated=ru.MUTEDURATION_SET,
    )


@handler("banduration")
async def cmd_banduration(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или изменить срок бана по умолчанию."""
    await _set_default_duration(
        message,
        command,
        bot,
        repos,
        access,
        name="banduration",
        field="ban_duration",
        current=ru.BANDURATION_CURRENT,
        updated=ru.BANDURATION_SET,
    )


@handler("editpolicy")
async def cmd_editpolicy(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Показать или изменить политику правок: ignore/reanalyze/delete."""
    if not await _allowed(message, bot, "editpolicy", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    raw = (command.args or "").strip().lower()
    if not raw:
        await message.answer(ru.EDITPOLICY_CURRENT.format(policy=chat.edit_policy))
        return

    policy = EDIT_POLICIES.get(raw)
    if policy is None:
        await message.answer(ru.EDITPOLICY_INVALID.format(value=escape(raw)))
        return

    changed = await repos.chats.update(chat.chat_id, edit_policy=policy) or chat
    await message.answer(ru.EDITPOLICY_SET.format(policy=changed.edit_policy))


@handler("lastlog")
async def cmd_lastlog(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Последние события модерации текущего чата."""
    if not await _allowed(message, bot, "lastlog", access):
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


@handler("diag")
async def cmd_diag(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Диагностика: БД, правила, списки и права бота в чате."""
    if not await _allowed(message, bot, "diag", access):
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
