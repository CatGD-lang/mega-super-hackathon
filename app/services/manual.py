"""Ручная модерация: разбор аргументов, поиск цели, защита и применение санкций.

Модуль не знает про ``Message`` целиком: хендлеры (``app.handlers.manual``)
отдают сюда уже готовые данные, а команды Telegram вызываются через ``Bot``,
который в тестах подменяется фейком.

Что делает любая ручная санкция (mute, ban, kick, warn):

1. проверяет, что цель не сам бот, не сам модератор и не админ/владелец
   чата (белый список от ручных наказаний НЕ защищает), а у бота есть права;
2. вызывает Telegram и только после успеха пишет в БД;
3. пишет событие в ``events`` (``verdict='block'``, ``action='manual:<вид>'``,
   ``rule_id`` пустой, модератор и причина — в ``findings_json``), чтобы
   санкция была видна в ``/lastlog`` и не искажала топ правил;
4. пишет строку в ``punishments`` (``source='manual'``, ``event_id`` — это событие).

``unmute``/``unban``/``unwarn`` ничего не наказывают: они лишь помечают
``revoked_at`` в ``punishments`` (и в ``warnings``), события не создают.
"""

from __future__ import annotations

import html
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import ChatPermissions

from app.db.event_provenance import record_event, trusted_bot_id
from app.db.repositories import Repositories, SeenUsersRepository
from app.services.strikes import DEFAULT_WARN_TTL, Punishment, StrikePolicy, format_duration
from app.services.telegram_executor import MUTE_PERMISSIONS
from app.texts import ru
from app.utils.duration import DurationError, DurationRangeError, parse_duration

# Числа короче этого не считаются id: «30» — это забытая единица срока.
MIN_ID_DIGITS = 5
MAX_REASON = 200
ADMIN_STATUSES = frozenset({"administrator", "creator"})

_DURATION_TOKEN = re.compile(r"(?:\d+[a-zа-яё]+)+", re.IGNORECASE)

# Права «по умолчанию», если get_chat() не вернул permissions.
DEFAULT_PERMISSIONS = ChatPermissions(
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


class ManualError(Exception):
    """Понятная пользователю причина отказа; ``text`` уже готов к отправке в чат."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


# --- Разбор аргументов -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TargetRef:
    """Указание на цель из текста команды: id, @ник или text_mention."""

    user_id: int | None = None
    username: str | None = None
    full_name: str = ""


@dataclass(frozen=True, slots=True)
class ParsedArgs:
    duration: int | None = None
    ref: TargetRef | None = None
    reason: str = ""


def parse_args(args: str, *, allow_duration: bool, allow_target: bool) -> ParsedArgs:
    """Разобрать ``[срок] [цель] [причина]``; срок и цель можно менять местами.

    Срок — подряд идущие ``30m``, ``2h``, ``1d``, ``1w`` (``м ч д н``), они
    складываются. Цель — ``@ник`` или число из 5+ цифр. Первое слово, не
    похожее ни на то ни на другое, начинает причину. ``allow_target=False``
    (команда ответом) не ищет цель в тексте: ``@ник`` тогда часть причины.
    """
    pieces: list[str] = []
    ref: TargetRef | None = None
    tokens = args.split()
    reason_start = len(tokens)
    for index, token in enumerate(tokens):
        if allow_duration and _DURATION_TOKEN.fullmatch(token):
            pieces.append(token)
        elif token.isdigit() and allow_target and ref is None and len(token) >= MIN_ID_DIGITS:
            ref = TargetRef(user_id=int(token))
        elif token.isdigit() and allow_duration and len(token) < MIN_ID_DIGITS:
            raise ManualError(ru.MANUAL_BAD_DURATION.format(value=html.escape(token)))
        elif token.startswith("@") and len(token) > 1 and allow_target and ref is None:
            ref = TargetRef(username=token[1:])
        else:
            reason_start = index
            break
    duration = _parse_pieces(pieces) if pieces else None
    reason = " ".join(tokens[reason_start:])[:MAX_REASON]
    return ParsedArgs(duration=duration, ref=ref, reason=reason)


def _parse_pieces(pieces: list[str]) -> int:
    text = " ".join(pieces)
    try:
        return parse_duration(text)
    except DurationRangeError as exc:
        raise ManualError(ru.MANUAL_DURATION_RANGE) from exc
    except DurationError as exc:
        raise ManualError(ru.MANUAL_BAD_DURATION.format(value=html.escape(text))) from exc


def _entity_kind(entity: Any) -> str:
    kind = getattr(entity, "type", "")
    return str(getattr(kind, "value", kind))


def _full_name(user: Any) -> str:
    name = getattr(user, "full_name", None)
    if name:
        return str(name)
    return str(getattr(user, "first_name", "") or "")


def message_args(message: Any, command_args: str | None) -> tuple[str, TargetRef | None]:
    """Аргументы команды и ``text_mention``, если он есть.

    У людей без ника упоминание — сущность ``text_mention`` с именем вместо
    ``@ника``; её текст вырезается из аргументов, чтобы имя (оно бывает из
    нескольких слов) не попало ни в срок, ни в причину. Смещения сущностей
    Telegram считает в UTF-16.
    """
    text = getattr(message, "text", None) or ""
    for entity in getattr(message, "entities", None) or ():
        user = getattr(entity, "user", None)
        if _entity_kind(entity) != "text_mention" or user is None:
            continue
        raw = text.encode("utf-16-le")
        start, end = entity.offset * 2, (entity.offset + entity.length) * 2
        rest = (raw[:start] + raw[end:]).decode("utf-16-le", errors="ignore")
        parts = rest.split(maxsplit=1)  # первое слово — сама команда
        ref = TargetRef(
            user_id=user.id,
            username=getattr(user, "username", None),
            full_name=_full_name(user),
        )
        return (parts[1] if len(parts) > 1 else ""), ref
    return (command_args or "").strip(), None


# --- Цель --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Target:
    user_id: int
    username: str | None = None
    full_name: str = ""

    @property
    def mention(self) -> str:
        """HTML для ответа: ``@ник`` или имя-ссылка (уведомление отправляется тихо)."""
        if self.username:
            return f"@{html.escape(self.username)}"
        label = html.escape(self.full_name) if self.full_name else str(self.user_id)
        return f'<a href="tg://user?id={self.user_id}">{label}</a>'


async def resolve_target(
    message: Any,
    ref: TargetRef | None,
    seen: SeenUsersRepository,
) -> Target:
    """Цель команды: реплай, затем text_mention/id/@ник. Иначе ``ManualError``.

    Ответ на служебное сообщение о создании темы форума не считается
    реплаем: Telegram подставляет его в каждое сообщение темы.
    """
    chat_id = message.chat.id
    reply = getattr(message, "reply_to_message", None)
    if reply is not None and getattr(reply, "forum_topic_created", None) is None:
        user = getattr(reply, "from_user", None)
        if user is not None:
            return Target(user.id, getattr(user, "username", None), _full_name(user))

    if ref is None:
        raise ManualError(ru.MANUAL_NO_TARGET)

    if ref.user_id is not None:
        known = await seen.get(chat_id, ref.user_id)
        return Target(
            ref.user_id,
            ref.username or (known.username if known else None),
            ref.full_name or (known.full_name if known else ""),
        )

    assert ref.username is not None
    row = await seen.find_by_username(chat_id, ref.username)
    if row is None:
        nick = f"@{html.escape(ref.username)}"
        raise ManualError(ru.MANUAL_UNKNOWN_USERNAME.format(username=nick))
    return Target(row.user_id, row.username, row.full_name)


# --- Ошибки Telegram ---------------------------------------------------------


def telegram_error_text(exc: TelegramAPIError) -> str:
    """Понятный ответ на отказ Telegram."""
    raw = str(getattr(exc, "message", "") or exc)
    low = raw.lower()
    if (
        isinstance(exc, TelegramForbiddenError)
        or "not enough rights" in low
        or "administrator" in low
        or "admin_required" in low
        or "owner" in low
    ):
        return ru.MANUAL_TG_NO_RIGHTS
    if "user not found" in low or "participant" in low:
        return ru.MANUAL_TG_NOT_FOUND
    return ru.MANUAL_TG_ERROR.format(error=html.escape(raw))


async def _call(method: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
    try:
        return await method(*args, **kwargs)
    except TelegramAPIError as exc:
        raise ManualError(telegram_error_text(exc)) from exc


# --- Сервис ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    """Итог команды: ``text`` — ответ в чат (None — молча), ``ok`` — санкция применена."""

    ok: bool
    text: str | None = None
    event_id: int | None = None


class ManualService:
    """Ручные санкции модератора. Состояния не хранит — создаётся на каждую команду."""

    def __init__(
        self,
        bot: Bot,
        repos: Repositories,
        *,
        warn_ttl: int = DEFAULT_WARN_TTL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.bot = bot
        self.repos = repos
        self.warn_ttl = warn_ttl
        self.clock = clock

    # --- команды ---------------------------------------------------------

    async def mute(
        self,
        chat_id: int,
        target: Target,
        *,
        moderator_id: int | None,
        duration: int | None = None,
        reason: str = "",
        message_id: int | None = None,
    ) -> Outcome:
        """Мут без срока — бессрочный (``duration`` None)."""
        try:
            await self._guard(chat_id, target.user_id, moderator_id)
            until = self._until(duration)
            await _call(
                self.bot.restrict_chat_member,
                chat_id,
                target.user_id,
                permissions=MUTE_PERMISSIONS,
                until_date=until,
            )
        except ManualError as exc:
            return Outcome(False, exc.text)
        event_id = await self._record(
            chat_id, target, "mute", moderator_id, reason, until=until, message_id=message_id
        )
        text = ru.MANUAL_MUTED.format(
            who=target.mention,
            duration=format_duration(duration or 0),
            reason=_reason_text(reason),
        )
        return Outcome(True, text, event_id)

    async def unmute(self, chat_id: int, target: Target, *, moderator_id: int | None) -> Outcome:
        """Вернуть права по умолчанию чата (``get_chat().permissions``)."""
        try:
            await self._guard(chat_id, target.user_id, moderator_id, protect=False)
            chat = await _call(self.bot.get_chat, chat_id)
            permissions = getattr(chat, "permissions", None) or DEFAULT_PERMISSIONS
            await _call(
                self.bot.restrict_chat_member,
                chat_id,
                target.user_id,
                permissions=permissions,
            )
        except ManualError as exc:
            return Outcome(False, exc.text)
        await self.repos.punishments.revoke_active(
            chat_id, target.user_id, ("mute",), now=self._now()
        )
        return Outcome(True, ru.MANUAL_UNMUTED.format(who=target.mention))

    async def ban(
        self,
        chat_id: int,
        target: Target,
        *,
        moderator_id: int | None,
        duration: int | None = None,
        reason: str = "",
        message_id: int | None = None,
    ) -> Outcome:
        try:
            await self._guard(chat_id, target.user_id, moderator_id)
            until = self._until(duration)
            await _call(self.bot.ban_chat_member, chat_id, target.user_id, until_date=until)
        except ManualError as exc:
            return Outcome(False, exc.text)
        event_id = await self._record(
            chat_id, target, "ban", moderator_id, reason, until=until, message_id=message_id
        )
        text = ru.MANUAL_BANNED.format(
            who=target.mention,
            duration=format_duration(duration or 0),
            reason=_reason_text(reason),
        )
        return Outcome(True, text, event_id)

    async def unban(self, chat_id: int, target: Target, *, moderator_id: int | None) -> Outcome:
        """Снять бан. ``only_if_banned``: участник чата при этом не исключается."""
        try:
            await self._guard(chat_id, target.user_id, moderator_id, protect=False)
            await _call(self.bot.unban_chat_member, chat_id, target.user_id, only_if_banned=True)
        except ManualError as exc:
            return Outcome(False, exc.text)
        await self.repos.punishments.revoke_active(
            chat_id, target.user_id, ("ban",), now=self._now()
        )
        return Outcome(True, ru.MANUAL_UNBANNED.format(who=target.mention))

    async def kick(
        self,
        chat_id: int,
        target: Target,
        *,
        moderator_id: int | None,
        reason: str = "",
        message_id: int | None = None,
    ) -> Outcome:
        """Бан и сразу разбан: человек уходит из чата, но может вернуться по ссылке."""
        try:
            await self._guard(chat_id, target.user_id, moderator_id)
            kind, _, complete = await self._enforce(Punishment.KICK, chat_id, target.user_id, 0)
        except ManualError as exc:
            return Outcome(False, exc.text)
        event_id = await self._record(
            chat_id, target, kind, moderator_id, reason, message_id=message_id
        )
        if not complete:
            return Outcome(False, ru.MANUAL_KICK_PARTIAL.format(who=target.mention), event_id)
        text = ru.MANUAL_KICKED.format(who=target.mention, reason=_reason_text(reason))
        return Outcome(True, text, event_id)

    async def warn(
        self,
        chat_id: int,
        target: Target,
        *,
        moderator_id: int | None,
        reason: str = "",
        message_id: int | None = None,
    ) -> Outcome:
        """Ручной варн в общем счётчике ``warnings`` и та же эскалация, что у автоконвейера.

        Меру на лимите выбирает ``StrikePolicy.escalate`` — одна политика чата
        для автоматических и ручных предупреждений.
        """
        now = self._now()
        chat = await self.repos.chats.get_or_create(chat_id)
        policy = StrikePolicy.from_chat(chat, warn_ttl=self.warn_ttl)
        active = await self.repos.warnings.count_active(chat_id, target.user_id, now=now)
        decision = policy.escalate(active)
        needs_telegram = decision.punishment is not Punishment.WARN

        try:
            await self._guard(chat_id, target.user_id, moderator_id, bot_rights=needs_telegram)
        except ManualError as exc:
            return Outcome(False, exc.text)

        await self.repos.warnings.add(
            chat_id,
            target.user_id,
            moderator_id=moderator_id,
            rule_id="manual",
            reason=reason or "manual",
            ttl_seconds=self.warn_ttl,
            now=now,
        )
        event_id = await self._record(
            chat_id, target, "warn", moderator_id, reason,
            message_id=message_id, until=now + self.warn_ttl,
        )
        count = decision.warnings_after
        if not needs_telegram:
            text = ru.MANUAL_WARNED.format(
                who=target.mention,
                count=count,
                limit=policy.max_warnings,
                reason=_reason_text(reason),
            )
            return Outcome(True, text, event_id)

        try:
            kind, until, complete = await self._enforce(
                decision.punishment, chat_id, target.user_id, decision.duration
            )
        except ManualError as exc:
            # Предупреждение уже выдано, а мера на лимите не прошла: говорим об этом прямо.
            return Outcome(False, exc.text, event_id)
        await self._record_escalation(
            chat_id, target, kind, until, moderator_id, event_id, decision.reason
        )
        if decision.reset_warnings:
            await self.repos.warnings.revoke_all_active(chat_id, target.user_id, now=self._now())
        text = ru.MANUAL_WARNED_LIMIT.format(
            who=target.mention,
            count=count,
            limit=policy.max_warnings,
            action=self._limit_text(decision.punishment, decision.duration),
            reason=_reason_text(reason),
        )
        if not complete:
            return Outcome(False, ru.MANUAL_KICK_PARTIAL.format(who=target.mention), event_id)
        return Outcome(True, text, event_id)

    async def unwarn(self, chat_id: int, target: Target, *, moderator_id: int | None) -> Outcome:
        """Снять все активные варны (счётчик обнуляется, история остаётся)."""
        now = self._now()
        count = await self.repos.warnings.revoke_all_active(chat_id, target.user_id, now=now)
        await self.repos.punishments.revoke_active(chat_id, target.user_id, ("warn",), now=now)
        if count == 0:
            return Outcome(True, ru.MANUAL_UNWARN_NONE.format(who=target.mention))
        return Outcome(True, ru.MANUAL_UNWARNED.format(who=target.mention, count=count))

    async def delete_messages(
        self,
        chat_id: int,
        *,
        message_id: int,
        command_message_id: int | None,
        author_id: int | None,
        moderator_id: int | None,
    ) -> Outcome:
        """``dm``: удалить сообщение из реплая и само сообщение с командой."""
        try:
            await self._guard(chat_id, author_id or 0, moderator_id, protect=False, right="delete")
            await _call(self.bot.delete_message, chat_id, message_id)
        except ManualError as exc:
            return Outcome(False, exc.text)
        if command_message_id is not None:
            try:
                await self.bot.delete_message(chat_id, command_message_id)
            except TelegramAPIError:
                pass  # команду могли удалить сами: это не ошибка
        event_id = None
        if author_id is not None:
            event_id = await self._record(
                chat_id,
                Target(author_id),
                "dm",
                moderator_id,
                "",
                message_id=message_id,
                punish=False,
            )
        return Outcome(True, None, event_id)

    # --- защита и права --------------------------------------------------

    async def _guard(
        self,
        chat_id: int,
        target_id: int,
        moderator_id: int | None,
        *,
        protect: bool = True,
        bot_rights: bool = True,
        right: str = "restrict",
    ) -> None:
        """Проверки перед санкцией; ``ManualError`` с готовым текстом при отказе."""
        if protect:
            if target_id == self.bot.id:
                raise ManualError(ru.MANUAL_PROTECT_BOT)
            if moderator_id is not None and target_id == moderator_id:
                raise ManualError(ru.MANUAL_PROTECT_SELF)
        if bot_rights:
            await self._check_bot_rights(chat_id, right)
        if protect and await self._is_admin(chat_id, target_id):
            raise ManualError(ru.MANUAL_PROTECT_ADMIN)

    async def _check_bot_rights(self, chat_id: int, right: str) -> None:
        label = ru.MANUAL_RIGHT_DELETE if right == "delete" else ru.MANUAL_RIGHT_RESTRICT
        attribute = "can_delete_messages" if right == "delete" else "can_restrict_members"
        try:
            member = await self.bot.get_chat_member(chat_id, self.bot.id)
        except TelegramAPIError as exc:
            raise ManualError(telegram_error_text(exc)) from exc
        status = _status(member)
        if status == "creator":
            return
        if status != "administrator":
            raise ManualError(ru.MANUAL_BOT_NOT_ADMIN.format(rights=label))
        if not getattr(member, attribute, False):
            raise ManualError(ru.MANUAL_BOT_NO_RIGHT.format(rights=label))

    async def _is_admin(self, chat_id: int, user_id: int) -> bool:
        try:
            member = await self.bot.get_chat_member(chat_id, user_id)
        except TelegramBadRequest:
            return False  # Telegram не знает такого участника: админом он быть не может
        except TelegramAPIError as exc:
            raise ManualError(ru.MANUAL_CANT_VERIFY) from exc
        return _status(member) in ADMIN_STATUSES

    # --- применение и запись ---------------------------------------------

    async def _enforce(
        self,
        punishment: Punishment,
        chat_id: int,
        user_id: int,
        duration: int,
    ) -> tuple[str, int | None, bool]:
        """Применить мут/бан/кик; вернуть (вид для журнала, until, доведено ли до конца)."""
        until = self._until(duration)
        if punishment is Punishment.MUTE:
            await _call(
                self.bot.restrict_chat_member,
                chat_id,
                user_id,
                permissions=MUTE_PERMISSIONS,
                until_date=until,
            )
            return "mute", until, True
        if punishment is Punishment.BAN:
            await _call(self.bot.ban_chat_member, chat_id, user_id, until_date=until)
            return "ban", until, True
        await _call(self.bot.ban_chat_member, chat_id, user_id)
        try:
            await self.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        except TelegramAPIError:
            return "ban", None, False  # человек остался в бане: так и записываем
        return "kick", None, True

    async def _record(
        self,
        chat_id: int,
        target: Target,
        kind: str,
        moderator_id: int | None,
        reason: str,
        *,
        until: int | None = None,
        message_id: int | None = None,
        punish: bool = True,
    ) -> int:
        """Событие в журнал и (для наказаний) строка в ``punishments``."""
        now = self._now()
        event_id = await record_event(
            self.repos.events,
            chat_id,
            bot_id=trusted_bot_id(self.bot) if message_id is not None else None,
            verdict="block",
            message_id=message_id,
            user_id=target.user_id,
            score=0,
            findings=[
                {
                    "rule_id": f"manual_{kind}",
                    "title": f"ручное: {kind}",
                    "category": "MANUAL",
                    "severity": "INFO",
                    "score": 0,
                    "moderator_id": moderator_id,
                    "reason": reason,
                }
            ],
            action=f"manual:{kind}",
            now=now,
        )
        if punish:
            await self.repos.punishments.add(
                chat_id,
                target.user_id,
                kind,
                source="manual",
                until=until,
                moderator_id=moderator_id,
                reason=reason,
                event_id=event_id,
                now=now,
            )
        return event_id

    async def _record_escalation(
        self,
        chat_id: int,
        target: Target,
        kind: str,
        until: int | None,
        moderator_id: int | None,
        event_id: int,
        reason: str,
    ) -> None:
        """Мера на лимите варнов: выбрана политикой чата, но запущена модератором."""
        await self.repos.punishments.add(
            chat_id,
            target.user_id,
            kind,
            source="auto",
            until=until,
            moderator_id=moderator_id,
            reason=f"лимит варнов ({reason})",
            event_id=event_id,
            now=self._now(),
        )

    @staticmethod
    def _limit_text(punishment: Punishment, duration: int) -> str:
        if punishment is Punishment.MUTE:
            return ru.MANUAL_LIMIT_MUTE.format(duration=format_duration(duration))
        if punishment is Punishment.BAN:
            return ru.MANUAL_LIMIT_BAN.format(duration=format_duration(duration))
        return ru.MANUAL_LIMIT_KICK

    def _now(self) -> int:
        return int(self.clock())

    def _until(self, duration: int | None) -> int | None:
        return None if not duration else self._now() + int(duration)


def _status(member: Any) -> str:
    raw = getattr(member, "status", "")
    return str(getattr(raw, "value", raw))


def _reason_text(reason: str) -> str:
    return ru.MANUAL_REASON.format(reason=html.escape(reason)) if reason else ""
