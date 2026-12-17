"""Стоп-слова (/stopword), иммунитет (/un), журнал-канал (/setlog, /testlog, /dellog),
правила чата (/rules, /setrules) и справка об участнике (/me).

Хендлеры регистрируются в реестре ``app.commands`` декоратором ``@handler`` и
подключаются к роутеру через ``bind_commands``; модуль должен быть импортирован
до сборки роутера (это делает ``app.handlers.commands``).

Логика вынесена в сервисы: ``app.services.stopwords`` (список и вес в
``chat_filters``), ``app.services.immunity`` (таблица ``immunities``),
``app.services.chat_rules`` (таблица ``chat_rules``), ``app.services.directory``
(данные для ``/me``). Цель команды ищет ``app.services.manual``. Здесь только
разбор аргументов, права и вызовы Bot API.
"""

from __future__ import annotations

import html
import re
import time

import aiosqlite
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandObject
from aiogram.types import ChatPermissions, Message

from app.analysis.stopwords import (
    MAX_LENGTH,
    MAX_SCORE,
    MAX_WORDS,
    MIN_LENGTH,
    MIN_SCORE,
    StopwordError,
)
from app.commands import Access, get_spec, handler
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed, is_chat_admin
from app.services.chat_rules import (
    CLEAR_WORDS,
    RULES_MAX_LENGTH,
    RulesRepository,
    render_rules_html,
)
from app.services.directory import MemberStatus, member_status
from app.services.immunity import ImmunityService
from app.services.manual import (
    ManualError,
    Target,
    message_args,
    parse_args,
    resolve_target,
)
from app.services.stopwords import AddStatus, StopwordService
from app.texts import ru
from app.utils.punishment_pages import render_punishment_pages

STOPWORD_ADD = frozenset({"add", "добавить"})
STOPWORD_DEL = frozenset({"del", "remove", "rm", "удалить", "убрать"})
STOPWORD_LIST = frozenset({"list", "список"})
STOPWORD_WEIGHT = frozenset({"weight", "вес"})
# Лимит задан в единицах UTF-16 с запасом на заголовок и остаток списка.
LIST_TEXT_LIMIT = 3000

LOG_TARGET_ID = re.compile(r"-?\d{5,20}")
LOG_TARGET_NAME = re.compile(r"@[A-Za-z][A-Za-z0-9_]{3,31}")

FULL_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


async def _allowed(message: Message, bot: Bot, name: str, access: Access | None) -> bool:
    return await ensure_allowed(message, bot, get_spec(name), access)


# --- /stopword ---------------------------------------------------------------


def _stopword_error_text(error: StopwordError) -> str:
    code = str(error)
    if code == "too_long":
        return ru.STOPWORD_TOO_LONG.format(max_length=MAX_LENGTH)
    if code == "too_short":
        return ru.STOPWORD_TOO_SHORT.format(min_length=MIN_LENGTH)
    return ru.STOPWORD_BLANK


def _render_words(words: tuple[str, ...]) -> str:
    shown: list[str] = []
    size = 0
    for index, word in enumerate(words):
        item = f"<code>{html.escape(word)}</code>"
        size += len(item.encode("utf-16-le")) // 2 + 2
        if size > LIST_TEXT_LIMIT:
            shown.append(f"и ещё {len(words) - index}")
            break
        shown.append(item)
    return ", ".join(shown)


@handler("stopword")
async def cmd_stopword(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Стоп-слова чата: add / del / list / weight.

    Слова нормализуются при добавлении, дубли не добавляются. Срабатывание —
    обычная находка (SPAM) с настраиваемым весом, по умолчанию уровня review.
    """
    if not await _allowed(message, bot, "stopword", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    service = StopwordService(repos.filters)
    parts = (command.args or "").strip().split(maxsplit=1)
    action = parts[0].lower() if parts else "list"
    rest = parts[1].strip() if len(parts) > 1 else ""

    if action in STOPWORD_LIST:
        current = await service.get(chat.chat_id)
        if not current.words:
            await message.answer(ru.STOPWORD_EMPTY)
            return
        await message.answer(
            ru.STOPWORD_LIST.format(
                count=len(current.words),
                limit=MAX_WORDS,
                score=current.score,
                words=_render_words(current.words),
            )
        )
    elif action in STOPWORD_ADD:
        await _stopword_add(message, service, chat.chat_id, rest)
    elif action in STOPWORD_DEL:
        if not rest:
            await message.answer(ru.STOPWORD_NEED_WORD.format(action="del"))
            return
        removed = await service.remove(chat.chat_id, rest)
        if removed is None:
            await message.answer(ru.STOPWORD_NOT_FOUND)
        else:
            await message.answer(ru.STOPWORD_REMOVED.format(word=html.escape(removed)))
    elif action in STOPWORD_WEIGHT:
        await _stopword_weight(message, service, chat.chat_id, rest)
    else:
        await message.answer(ru.STOPWORD_USAGE.format(limit=MAX_WORDS, max_length=MAX_LENGTH))


async def _stopword_add(message: Message, service: StopwordService, chat_id: int, raw: str) -> None:
    if not raw:
        await message.answer(ru.STOPWORD_NEED_WORD.format(action="add"))
        return
    try:
        result = await service.add(chat_id, raw)
    except StopwordError as error:
        await message.answer(_stopword_error_text(error))
        return
    word = html.escape(result.word)
    if result.status is AddStatus.DUPLICATE:
        await message.answer(ru.STOPWORD_EXISTS.format(word=word))
    elif result.status is AddStatus.LIMIT:
        await message.answer(ru.STOPWORD_LIMIT.format(limit=MAX_WORDS))
    else:
        count = len((await service.get(chat_id)).words)
        await message.answer(ru.STOPWORD_ADDED.format(word=word, count=count, limit=MAX_WORDS))


async def _stopword_weight(
    message: Message, service: StopwordService, chat_id: int, raw: str
) -> None:
    if not raw:
        current = await service.get(chat_id)
        await message.answer(ru.STOPWORD_WEIGHT_CURRENT.format(score=current.score))
        return
    if not raw.isdecimal() or not MIN_SCORE <= int(raw) <= MAX_SCORE:
        await message.answer(
            ru.STOPWORD_WEIGHT_BAD.format(min_score=MIN_SCORE, max_score=MAX_SCORE)
        )
        return
    await service.set_score(chat_id, int(raw))
    await message.answer(ru.STOPWORD_WEIGHT_SET.format(score=int(raw)))


# --- /un ---------------------------------------------------------------------


def _utc(moment: int, fmt: str) -> str:
    """Время в UTC с пометкой: часовой пояс сервера пользователю неизвестен."""
    return time.strftime(fmt, time.gmtime(moment)) + " UTC"


async def _find_target(
    message: Message,
    command: CommandObject,
    repos: Repositories,
) -> Target | None:
    """Цель команды: реплай, ``text_mention``, id или ``@ник``.

    ``None`` — цель не указана вовсе; ``ManualError`` — указана, но не найдена.
    """
    reply = getattr(message, "reply_to_message", None)
    has_reply = (
        reply is not None
        and getattr(reply, "forum_topic_created", None) is None
        and getattr(reply, "from_user", None) is not None
    )
    args, mention = message_args(message, command.args)
    parsed = parse_args(args, allow_duration=False, allow_target=not has_reply)
    ref = mention or parsed.ref
    try:
        return await resolve_target(message, ref, repos.seen_users)
    except ManualError:
        if ref is None:
            return None
        raise


async def _default_permissions(bot: Bot, chat_id: int) -> ChatPermissions:
    """Права чата по умолчанию; если узнать не вышло — обычные права участника."""
    try:
        info = await bot.get_chat(chat_id)
    except TelegramAPIError:
        return FULL_PERMISSIONS
    return getattr(info, "permissions", None) or FULL_PERMISSIONS


async def _lift_restriction(bot: Bot, chat_id: int, user_id: int) -> str:
    """Снять ограничение в Telegram: ``lifted``, ``none`` (не было), ``failed``, ``unknown``."""
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError:
        return "unknown"
    status = str(getattr(member.status, "value", member.status))
    if status != "restricted":
        return "none"
    permissions = await _default_permissions(bot, chat_id)
    try:
        await bot.restrict_chat_member(chat_id, user_id, permissions=permissions)
    except TelegramAPIError:
        return "failed"
    return "lifted"


@handler("un")
async def cmd_un(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Иммунитет на 5 минут: автоматическая модерация участника не трогает.

    Если участник ограничен, ограничение снимается (права чата по умолчанию),
    а мут бота помечается снятым в журнале наказаний.
    """
    if not await _allowed(message, bot, "un", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    service = ImmunityService(repos)
    try:
        target = await _find_target(message, command, repos)
    except ManualError as error:
        await message.answer(error.text)
        return
    if target is None:
        await message.answer(ru.UN_USAGE.format(minutes=service.duration // 60))
        return

    granted_by = message.from_user.id if message.from_user else None
    until = await service.grant(chat.chat_id, target.user_id, granted_by=granted_by)
    lines = [
        ru.UN_GRANTED.format(
            who=target.mention,
            minutes=service.duration // 60,
            until=_utc(until, "%H:%M"),
        )
    ]

    outcome = await _lift_restriction(bot, chat.chat_id, target.user_id)
    if outcome in {"lifted", "none"}:
        await service.mark_unmuted(chat.chat_id, target.user_id)
    if outcome == "lifted":
        lines.append(ru.UN_LIFTED.format(who=target.mention))
    elif outcome == "failed":
        lines.append(ru.UN_LIFT_FAILED)
    await message.answer("\n".join(lines))


# --- журнал-канал ------------------------------------------------------------


def _chat_title(message: Message, chat_title: str | None) -> str:
    return html.escape(chat_title or message.chat.title or str(message.chat.id))


@handler("setlog")
async def cmd_setlog(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Привязать канал журнала: уведомления модерации пойдут туда.

    Канал должен существовать, привязывающий обязан быть его админом (иначе
    чужой канал можно засыпать уведомлениями), а бот — уметь туда писать:
    это проверяется настоящей записью.
    """
    if not await _allowed(message, bot, "setlog", access):
        return

    args = (command.args or "").split()
    if not args:
        await message.answer(ru.LOG_USAGE)
        return
    raw = args[0]
    target: int | str
    if LOG_TARGET_ID.fullmatch(raw):
        target = int(raw)
    elif LOG_TARGET_NAME.fullmatch(raw):
        target = raw
    else:
        await message.answer(ru.LOG_BAD_TARGET)
        return

    try:
        info = await bot.get_chat(target)
    except TelegramAPIError:
        await message.answer(ru.LOG_NOT_FOUND)
        return
    if str(getattr(info.type, "value", info.type)) == "private":
        await message.answer(ru.LOG_PRIVATE_CHAT)
        return

    user = message.from_user
    if user is None or not await is_chat_admin(bot, info.id, user.id):
        await message.answer(ru.LOG_NOT_ADMIN)
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    try:
        await bot.send_message(
            info.id,
            ru.LOG_LINKED_NOTE.format(title=_chat_title(message, chat.title)),
            disable_notification=True,
        )
    except TelegramAPIError:
        await message.answer(ru.LOG_CANT_WRITE)
        return

    await repos.chats.update(chat.chat_id, log_channel_id=info.id)
    if chat.log_channel_id is not None and chat.log_channel_id != info.id:
        await message.answer(ru.LOG_REPLACED.format(old=chat.log_channel_id, channel_id=info.id))
    else:
        await message.answer(ru.LOG_SET.format(channel_id=info.id))


@handler("testlog")
async def cmd_testlog(
    message: Message,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Отправить пробную запись в привязанный канал журнала."""
    if not await _allowed(message, bot, "testlog", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    if chat.log_channel_id is None:
        await message.answer(ru.LOG_NOT_SET)
        return
    try:
        await bot.send_message(
            chat.log_channel_id,
            ru.LOG_TEST_NOTE.format(title=_chat_title(message, chat.title), chat_id=chat.chat_id),
            disable_notification=True,
        )
    except TelegramAPIError:
        await message.answer(ru.LOG_TEST_FAILED)
        return
    await message.answer(ru.LOG_TEST_OK.format(channel_id=chat.log_channel_id))


@handler("dellog")
async def cmd_dellog(
    message: Message,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Отвязать канал журнала: уведомления снова идут в сам чат."""
    if not await _allowed(message, bot, "dellog", access):
        return

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    if chat.log_channel_id is None:
        await message.answer(ru.LOG_NOT_SET)
        return
    await repos.chats.update(chat.chat_id, log_channel_id=None)
    await message.answer(ru.LOG_DELETED)


# --- правила чата ------------------------------------------------------------


@handler("rules")
async def cmd_rules(
    message: Message,
    bot: Bot,
    db: aiosqlite.Connection,
    access: Access | None = None,
) -> None:
    """Текст правил чата — всем."""
    if not await _allowed(message, bot, "rules", access):
        return
    text = await RulesRepository(db).get(message.chat.id)
    if text is None:
        await message.answer(ru.RULES_EMPTY)
        return
    plain = html.escape(text)
    try:
        formatted = render_rules_html(text)
    except ValueError:
        formatted = plain  # Старые правила могли содержать текст, похожий на HTML.
    try:
        await message.answer(ru.RULES_SHOW.format(text=formatted))
    except TelegramBadRequest as exc:
        if formatted == plain or "can't parse entities" not in str(exc).lower():
            raise
        await message.answer(ru.RULES_SHOW.format(text=plain))


@handler("setrules")
async def cmd_setrules(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db: aiosqlite.Connection,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Задать правила чата; ``off`` очищает, без текста — подсказка."""
    if not await _allowed(message, bot, "setrules", access):
        return

    await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    rules = RulesRepository(db)
    text = (command.args or "").strip()
    if not text:
        current = await rules.get(message.chat.id)
        await message.answer(
            ru.SETRULES_USAGE.format(
                limit=RULES_MAX_LENGTH,
                current=(
                    ru.SETRULES_CURRENT_NONE
                    if current is None
                    else ru.SETRULES_CURRENT_SET.format(length=len(current))
                ),
            )
        )
        return
    if text.lower() in CLEAR_WORDS:
        cleared = await rules.clear(message.chat.id)
        await message.answer(ru.SETRULES_CLEARED if cleared else ru.SETRULES_NOTHING)
        return
    if len(text) > RULES_MAX_LENGTH:
        await message.answer(ru.SETRULES_TOO_LONG.format(length=len(text), limit=RULES_MAX_LENGTH))
        return
    try:
        render_rules_html(text)
    except ValueError:
        await message.answer(ru.SETRULES_BAD_HTML)
        return
    updated_by = message.from_user.id if message.from_user else None
    await rules.set(message.chat.id, text, updated_by=updated_by)
    await message.answer(ru.SETRULES_SET.format(length=len(text)))


# --- /me ---------------------------------------------------------------------


def _render_punishments(status: MemberStatus) -> list[str]:
    if status.punishments is None:
        return [ru.STATUS_PUNISHMENTS_UNKNOWN]
    if not status.punishments:
        return [ru.STATUS_NO_PUNISHMENTS]
    parts = []
    for item in status.punishments:
        until = (
            ru.STATUS_FOREVER
            if item.until is None
            else ru.STATUS_UNTIL.format(time=_utc(item.until, "%d.%m.%Y %H:%M"))
        )
        parts.append(
            ru.STATUS_PUNISHMENT.format(
                kind=ru.STATUS_KINDS.get(item.kind, "неизвестное ограничение"), until=until
            )
        )
    return parts


@handler("me")
async def cmd_me(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories,
    access: Access | None = None,
) -> None:
    """Вход в чат, активные варны и действующие наказания: свои или ``[цель]``."""
    if not await _allowed(message, bot, "me", access):
        return

    try:
        target = await _find_target(message, command, repos)
    except ManualError as error:
        await message.answer(error.text)
        return
    if target is None:
        user = message.from_user
        if user is None:
            await message.answer(ru.STATUS_NO_TARGET)
            return
        target = Target(
            user.id, getattr(user, "username", None), getattr(user, "full_name", "") or ""
        )
        title = ru.STATUS_SELF
    else:
        title = ru.STATUS_OTHER.format(who=target.mention)

    chat = await repos.chats.get_or_create(message.chat.id, title=message.chat.title)
    status = await member_status(repos, chat.chat_id, target.user_id, warn_limit=chat.max_warnings)
    joined = ru.STATUS_UNKNOWN if status.joined_at is None else _utc(status.joined_at, "%d.%m.%Y")

    def render(punishments: str) -> str:
        return ru.STATUS.format(
            title=title,
            joined=joined,
            warnings=status.warnings,
            limit=status.warn_limit,
            punishments=punishments,
        )

    for page in render_punishment_pages(render, _render_punishments(status)):
        await message.answer(page)
