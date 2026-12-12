"""Сотрудники чата: ``staff``, ``staffadd``, ``staffdel`` (только админы Telegram).

Роли (moderator, auditor) хранятся в ``staff`` и привязаны к чату; цель
находится так же, как у ручных санкций (реплай, @ник, id). Каждое изменение
пишется в журнал событий (``events``, действие ``staff:*``).
Хендлеры вешаются на реестр командой ``@handler`` (роутера у модуля нет).
Данные берутся из ``repos``; аргумент ``db`` оставлен для старых вызовов.
"""

from __future__ import annotations

import html
from typing import Any

import aiosqlite
from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.types import Message

from app.commands import Access, get_spec, handler
from app.db.contract.protocol import Store
from app.db.repositories import Repositories
from app.filters.roles import ensure_allowed
from app.handlers.manual import _moderator_id, _say
from app.services.manual import (
    ManualError,
    Target,
    message_args,
    parse_args,
    resolve_target,
)
from app.services.staff import AUDITOR, MODERATOR, parse_role
from app.texts import ru

ROLE_LABELS = {MODERATOR: ru.ROLE_MODERATOR, AUDITOR: ru.ROLE_AUDITOR}


def _has_reply(message: Message) -> bool:
    reply = getattr(message, "reply_to_message", None)
    return (
        reply is not None
        and getattr(reply, "forum_topic_created", None) is None
        and getattr(reply, "from_user", None) is not None
    )


async def _journal(
    repos: Repositories | Store,
    chat_id: int,
    target: Target,
    *,
    action: str,
    role: str | None,
    moderator_id: int | None,
) -> None:
    """Запись в журнал: кто, кого и в какую роль."""
    await repos.events.add(
        chat_id,
        user_id=target.user_id,
        verdict="allow",
        action=f"staff:{action}",
        rule_id=f"staff_{action}",
        findings=[
            {
                "rule_id": f"staff_{action}",
                "title": f"сотрудники: {action}",
                "category": "STAFF",
                "severity": "INFO",
                "score": 0,
                "moderator_id": moderator_id,
                "role": role,
            }
        ],
    )


async def _target(
    message: Message,
    repos: Repositories | Store,
    moderation: Any,
    ref_text: str,
    mention: Any,
) -> Target | None:
    """Цель из реплая / @ника / id; None — ответ с ошибкой уже отправлен."""
    try:
        parsed = parse_args(ref_text, allow_duration=False, allow_target=not _has_reply(message))
        return await resolve_target(message, mention or parsed.ref, repos.seen_users)
    except ManualError as exc:
        await _say(message, moderation, exc.text)
        return None


@handler("staff")
async def cmd_staff(
    message: Message,
    bot: Bot,
    repos: Repositories | Store,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``staff``: сотрудники чата и их роли."""
    if not await ensure_allowed(message, bot, get_spec("staff"), access, repos.staff):
        return
    members = await repos.staff.list(message.chat.id)
    if not members:
        await message.answer(ru.STAFF_EMPTY)
        return
    lines = []
    for member in members:
        seen = await repos.seen_users.get(message.chat.id, member.user_id)
        who = Target(
            member.user_id, seen.username if seen else None, seen.full_name if seen else ""
        )
        role = ROLE_LABELS.get(member.role, html.escape(member.role))
        lines.append(ru.STAFF_ENTRY.format(who=who.mention, role=role))
    await message.answer(ru.STAFF_LIST.format(members="\n".join(lines)))


@handler("staffadd")
async def cmd_staffadd(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories | Store,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``staffadd <moderator|auditor> [цель]``: назначить или сменить роль."""
    if not await ensure_allowed(message, bot, get_spec("staffadd"), access, repos.staff):
        return
    args, mention = message_args(message, command.args)
    words = args.split()
    role = next((r for r in map(parse_role, words) if r), None)
    if role is None:
        await _say(message, moderation, ru.STAFF_ADD_USAGE)
        return
    words.remove(next(w for w in words if parse_role(w) == role))
    target = await _target(message, repos, moderation, " ".join(words), mention)
    if target is None:
        return
    if target.user_id == getattr(bot, "id", None) or getattr(
        getattr(getattr(message, "reply_to_message", None), "from_user", None), "is_bot", False
    ):
        await _say(message, moderation, ru.STAFF_IS_BOT)
        return

    chat_id = message.chat.id
    moderator_id = _moderator_id(message)
    result = await repos.staff.set_role(chat_id, target.user_id, role, added_by=moderator_id)
    label = ROLE_LABELS[role]
    if result == "same":
        text = ru.STAFF_SAME.format(who=target.mention, role=label)
    else:
        await _journal(repos, chat_id, target, action=result, role=role, moderator_id=moderator_id)
        template = ru.STAFF_ADDED if result == "added" else ru.STAFF_CHANGED
        text = template.format(who=target.mention, role=label)
    await _say(message, moderation, text)


@handler("staffdel")
async def cmd_staffdel(
    message: Message,
    command: CommandObject,
    bot: Bot,
    repos: Repositories | Store,
    db: aiosqlite.Connection | None = None,
    moderation: Any = None,
    access: Access | None = None,
) -> None:
    """``staffdel [цель]``: снять роль сотрудника."""
    if not await ensure_allowed(message, bot, get_spec("staffdel"), access, repos.staff):
        return
    args, mention = message_args(message, command.args)
    if not _has_reply(message) and mention is None and not args.strip():
        await _say(message, moderation, ru.STAFF_DEL_USAGE)
        return
    target = await _target(message, repos, moderation, args, mention)
    if target is None:
        return
    chat_id = message.chat.id
    if not await repos.staff.remove(chat_id, target.user_id):
        await _say(message, moderation, ru.STAFF_NOT_FOUND.format(who=target.mention))
        return
    await _journal(
        repos, chat_id, target, action="remove", role=None, moderator_id=_moderator_id(message)
    )
    await _say(message, moderation, ru.STAFF_REMOVED.format(who=target.mention))
