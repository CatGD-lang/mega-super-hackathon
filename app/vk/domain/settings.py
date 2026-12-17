"""VK command settings using only scoped storage and shared validation policies."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from asyncio import Lock
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from pathlib import Path
from weakref import WeakKeyDictionary

from app.analysis.stopwords import (
    DETECTOR_NAME,
    MAX_LENGTH,
    MAX_SCORE,
    MAX_WORDS,
    MIN_LENGTH,
    MIN_SCORE,
    StopwordError,
)
from app.db.contract.models import Chat, ChatFilter
from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox, _SQLiteStore
from app.db.vk_storage.moderation import _chat, _check_message
from app.db.vk_storage.scoped import ChatRef, ScopedStore
from app.services.stopwords import (
    AddStatus,
    StopwordService,
    plan_add,
    plan_remove,
    read_stopwords,
    stopword_options,
)
from app.services.strikes import format_duration
from app.services.warn_settings import describe_chat_limit, parse_warn_action, parse_warn_limit
from app.texts import labels, ru
from app.utils.duration import parse_duration
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import is_human
from app.vk.domain.presentation import template

MODES = frozenset({"off", "review", "auto"})
OFF_DURATIONS = frozenset({"0", "off", "нет", "бессрочно", "навсегда"})
EDIT_POLICIES = {
    "ignore": "ignore", "игнор": "ignore", "не проверять": "ignore",
    "reanalyze": "reanalyze", "проверять": "reanalyze", "delete": "delete", "удалять": "delete",
}
EDIT_LIMITATION = "Полная доставка входящих правок в VK не подтверждена."
_LOCAL_EFFECTS = "Мут и бан в VK — локальные меры, зависящие от прав бота и наблюдаемости событий."
SETTINGS_COMMANDS = frozenset({
    "settings", "mode", "on", "off", "threshold", "muteduration", "banduration",
    "editpolicy", "warnlimit", "warnaction", "dellog",
})
STOPWORD_OPS = {
    "list": "list", "список": "list", "add": "add", "добавить": "add",
    "del": "remove", "remove": "remove", "rm": "remove", "удалить": "remove",
    "убрать": "remove", "weight": "weight", "вес": "weight",
}
_WRITABLE_FIELDS = {
    "mode": {"mode"}, "on": {"mode"}, "off": {"mode"},
    "threshold": {"review_threshold", "block_threshold"},
    "muteduration": {"mute_duration"}, "banduration": {"ban_duration"},
    "editpolicy": {"edit_policy"}, "warnlimit": {"max_warnings"},
    "warnaction": {"limit_action", "limit_duration"}, "dellog": {"log_channel_id"},
}
_STOPWORD_LOCKS: WeakKeyDictionary[ScopedStore, Lock] = WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class SettingsChange:
    fields: tuple[tuple[str, str | int | None], ...] = ()


@dataclass(frozen=True, slots=True)
class StopwordArgs:
    operation: str
    word: str = ""
    score: int | None = None


def small_number(raw: str, *, max_digits: int = 3) -> int:
    if not re.fullmatch(rf"[0-9]{{1,{max_digits}}}", raw):
        raise ValueError("invalid integer")
    return int(raw)


def parse_setting(name: str, raw: str) -> SettingsChange:
    raw = " ".join(raw.lower().split())
    if name in {"on", "off", "settings", "dellog"}:
        if raw:
            raise ValueError("unexpected arguments")
        if name in {"on", "off"}:
            return SettingsChange((("mode", "review" if name == "on" else "off"),))
    if not raw:
        return SettingsChange()
    if name == "mode" and raw in MODES:
        return SettingsChange((("mode", raw),))
    if name == "threshold":
        review, block = map(small_number, raw.split())
        if 0 <= review < block <= 100:
            return SettingsChange((("review_threshold", review), ("block_threshold", block)))
    if name in {"muteduration", "banduration"}:
        seconds = 0 if raw in OFF_DURATIONS else parse_duration(raw)
        field = "mute_duration" if name == "muteduration" else "ban_duration"
        return SettingsChange(((field, seconds),))
    if name == "editpolicy" and raw in EDIT_POLICIES:
        return SettingsChange((("edit_policy", EDIT_POLICIES[raw]),))
    if name == "warnlimit":
        small_number(raw)
        limit = parse_warn_limit(raw)
        if limit is not None:
            return SettingsChange((("max_warnings", limit),))
    if name == "warnaction":
        action = parse_warn_action(raw)
        return SettingsChange((
            ("limit_action", action.action.value if action.action else None),
            ("limit_duration", action.duration),
        ))
    raise ValueError("invalid setting")


def parse_stopword(raw: str) -> StopwordArgs:
    if not raw:
        return StopwordArgs("list")
    head, *rest = raw.split(maxsplit=1)
    op = STOPWORD_OPS.get(head.lower())
    if op == "list" and not rest:
        return StopwordArgs(op)
    if op in {"add", "remove"} and rest:
        return StopwordArgs(op, rest[0])
    if op == "weight":
        value = small_number(rest[0]) if rest else None
        if value is None or MIN_SCORE <= value <= MAX_SCORE:
            return StopwordArgs(op, score=value)
    raise ValueError("invalid stopword operation")


def stopword_usage(raw: str) -> str:
    parts = raw.split(maxsplit=1)
    operation = STOPWORD_OPS.get(parts[0].lower()) if parts else None
    if operation in {"add", "remove"} and len(parts) == 1:
        text = ru.STOPWORD_NEED_WORD.format(action="add" if operation == "add" else "del")
    elif operation == "weight":
        text = ru.STOPWORD_WEIGHT_BAD.format(min_score=MIN_SCORE, max_score=MAX_SCORE)
    else:
        text = ru.STOPWORD_USAGE.format(limit=MAX_WORDS, max_length=MAX_LENGTH)
    return template(text)


def _stopword_error(error: StopwordError) -> str:
    text = {"too_long": ru.STOPWORD_TOO_LONG.format(max_length=MAX_LENGTH),
            "too_short": ru.STOPWORD_TOO_SHORT.format(min_length=MIN_LENGTH)}
    return template(text.get(str(error), ru.STOPWORD_BLANK))


def _added(status: AddStatus, word: str, count: int) -> str:
    text = {AddStatus.ADDED: ru.STOPWORD_ADDED, AddStatus.DUPLICATE: ru.STOPWORD_EXISTS,
            AddStatus.LIMIT: ru.STOPWORD_LIMIT}[status]
    return template(text.format(word=escape(word), count=count, limit=MAX_WORDS))


def _removed(word: str | None) -> str:
    text = ru.STOPWORD_REMOVED.format(word=escape(word)) if word else ru.STOPWORD_NOT_FOUND
    return template(text)


def _term(seconds: int) -> str:
    return format_duration(seconds)


def _render_setting(name: str, row: Chat, previous: Chat | None = None) -> str:
    mode = labels.MODES.get(row.mode, "не распознан")
    thresholds = dict(review=row.review_threshold, block=row.block_threshold)
    notice = "Автоматические действия зависят от допусков и прав бота в VK."
    if name == "dellog":
        text = ru.LOG_DELETED.replace("Канал журнала отключён", "Беседа журнала отключена")
    elif name in {"mode", "on", "off"}:
        if previous is None:
            text = ru.MODE_CURRENT.format(mode=mode, **thresholds).split("\n\nВ режиме", 1)[0]
        elif previous.mode == row.mode:
            text = ru.MODE_SAME.format(mode=mode)
        elif name == "on":
            text = ru.MODE_ON
        elif name == "off":
            text = ru.MODE_OFF
        else:
            text = ru.MODE_SET.format(new=mode, old=labels.MODES.get(previous.mode, "не распознан"))
        if row.mode != "off":
            text += "\n\n" + notice
    elif name == "threshold":
        text = (ru.THRESHOLD_SET if previous else ru.THRESHOLD_CURRENT).format(**thresholds)
    elif name == "editpolicy":
        text = (ru.EDITPOLICY_SET if previous else ru.EDITPOLICY_CURRENT).format(
            policy=labels.EDITS.get(row.edit_policy, "не распознана"),
        ) + "\n\n" + EDIT_LIMITATION
    elif name in {"warnlimit", "warnaction"}:
        if name == "warnlimit":
            message = ru.WARNLIMIT_SET if previous else ru.WARNLIMIT_CURRENT
        else:
            message = ru.WARNACTION_SET if previous else ru.WARNACTION_CURRENT
        text = message.format(limit=row.max_warnings, action=describe_chat_limit(row))
        text += "\n\n" + _LOCAL_EFFECTS
    elif name == "muteduration":
        text = (ru.MUTEDURATION_SET if previous else ru.MUTEDURATION_CURRENT).format(
            duration=_term(row.mute_duration),
        )
    else:
        text = (ru.BANDURATION_SET if previous else ru.BANDURATION_CURRENT).format(
            duration=_term(row.ban_duration),
        )
    return template(text)


class ChatSettings(_SQLiteStore):
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)

    async def change(
        self, claim: InboxClaim, chat: ChatRef, name: str, change: SettingsChange,
        *, expected_org: int | None,
    ) -> bool:
        if not change.fields and name != "dellog":
            return False  # Getters use the normal scoped repository path.
        if not _check_message(claim, chat) or not is_human(claim.event.native_author_id):
            return True
        fields = {"log_channel_id": None} if name == "dellog" else dict(change.fields)
        if fields.keys() != _WRITABLE_FIELDS.get(name):
            raise ValueError("Invalid VK settings fields")
        assignments = ", ".join(f"{field} = ?" for field in fields)

        def write(conn: sqlite3.Connection, now: float) -> None:
            row = _chat(conn, chat)
            if (row is None or row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL):
                return
            effective = Chat.from_row({**dict(row), **fields})
            if not ReplyQueue.complete_in_transaction(
                conn, now, claim, (_render_setting(name, effective, Chat.from_row(row)),),
            ):
                return
            conn.execute(
                f"UPDATE chats SET {assignments}, updated_at = ? WHERE platform = 'vk' "
                "AND bot_id = ? AND chat_id = ? AND native_peer_id = ?",
                (*fields.values(), int(now), chat.bot_id, chat.chat_id, chat.native_peer_id),
            )

        await self._run(write)
        return True

    async def stopword(
        self, claim: InboxClaim, chat: ChatRef, args: StopwordArgs, *, expected_org: int | None,
    ) -> bool:
        if args.operation not in {"add", "remove"} and args.score is None:
            return False
        if not _check_message(claim, chat) or not is_human(claim.event.native_author_id):
            return True

        def write(conn: sqlite3.Connection, now: float) -> None:
            chat_row = _chat(conn, chat)
            if (chat_row is None or chat_row["org_id"] != expected_org
                    or now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return
            data = conn.execute(
                """SELECT chat_id, detector, enabled, weight, threshold, options_json
                   FROM chat_filters WHERE platform = 'vk' AND chat_id = ? AND detector = ?""",
                (chat.chat_id, DETECTOR_NAME),
            ).fetchone()
            row = ChatFilter.from_row(data) if data is not None else None
            current = read_stopwords(row)
            options = None
            if args.operation == "add":
                try:
                    result = plan_add(current, args.word)
                except StopwordError as error:
                    text = _stopword_error(error)
                else:
                    added = result.status is AddStatus.ADDED
                    text = _added(result.status, result.word, len(current.words) + added)
                    if added:
                        options = stopword_options(
                            row, (*current.words, result.word), current.score,
                        )
            elif args.operation == "remove":
                word = plan_remove(current, args.word)
                text = _removed(word)
                if word is not None:
                    words = tuple(item for item in current.words if item != word)
                    options = stopword_options(row, words, current.score)
            else:
                assert args.operation == "weight" and args.score is not None
                options = stopword_options(row, current.words, args.score)
                text = template(ru.STOPWORD_WEIGHT_SET.format(score=args.score))
            committed = ReplyQueue.complete_in_transaction(conn, now, claim, (text,))
            if committed and options is not None:
                conn.execute(
                    """INSERT INTO chat_filters(platform, chat_id, detector, options_json)
                       VALUES ('vk', ?, ?, ?)
                       ON CONFLICT(platform, chat_id, detector) DO UPDATE
                       SET options_json = excluded.options_json""",
                    (chat.chat_id, DETECTOR_NAME, json.dumps(options, ensure_ascii=False,
                                                            sort_keys=True)),
                )

        await self._run(write)
        return True


async def apply_setting(
    name: str, change: SettingsChange, chat: ChatRef, store: ScopedStore,
) -> str:
    if name == "dellog":
        return (
            template(ru.LOG_DELETED.replace("Канал журнала отключён", "Беседа журнала отключена"))
            if await store.set_log_chat(chat, None) else "Настройки беседы недоступны."
        )
    previous = await store.get_chat(chat)
    row = (
        await store.update_chat(chat, **dict(change.fields))
        if change.fields else previous
    )
    if row is None:
        return "Настройки беседы недоступны."
    if name == "settings":
        log = await store.resolve_log_chat(chat)
        whitelist = await store.list_whitelist(chat)
        return template(ru.SETTINGS.replace("Канал журнала", "Беседа журнала").format(
            mode=labels.MODES.get(row.mode, "не распознан"), review=row.review_threshold,
            block=row.block_threshold, max_warnings=row.max_warnings,
            limit_action=describe_chat_limit(row), mute=_term(row.mute_duration),
            ban=_term(row.ban_duration),
            first=labels.FIRST_MESSAGE.get(row.first_message_action, "нет данных"),
            edit=labels.EDITS.get(row.edit_policy, "нет данных"),
            log=log.native_peer_id if log else "не задана", whitelisted=len(whitelist),
        ) + "\n\n" + EDIT_LIMITATION + " " + _LOCAL_EFFECTS)
    return _render_setting(name, row, previous if change.fields else None)


class _ScopedFilters:
    """The two filter methods shared by StopwordService, bound to one ChatRef."""

    def __init__(self, store: ScopedStore, chat: ChatRef) -> None:
        self.store = store
        self.chat = chat

    async def get(self, chat_id: int, detector: str) -> ChatFilter | None:
        if chat_id != self.chat.chat_id:
            raise ValueError("unexpected chat")
        return next((row for row in await self.store.list_filters(self.chat)
                     if row.detector == detector), None)

    async def upsert(
        self, chat_id: int, detector: str, *, enabled: bool, weight: float,
        threshold: int | None, options: dict,
    ) -> ChatFilter:
        if chat_id != self.chat.chat_id:
            raise ValueError("unexpected chat")
        return await self.store.set_filter(
            self.chat, detector, enabled=enabled, weight=weight,
            threshold=threshold, options=options,
        )


async def apply_stopword(args: StopwordArgs, chat: ChatRef, store: ScopedStore) -> tuple[str, ...]:
    # Serialize read/modify/write for callers using the same store. The port
    # does not offer a cross-connection compare-and-swap for filter options.
    lock = _STOPWORD_LOCKS.setdefault(store, Lock())
    async with lock:
        service = StopwordService(_ScopedFilters(store, chat))  # type: ignore[arg-type]
        cid = chat.chat_id
        if args.operation == "add":
            try:
                result = await service.add(cid, args.word)
            except StopwordError as error:
                return (_stopword_error(error),)
            return (_added(result.status, result.word, len((await service.get(cid)).words)),)
        if args.operation == "remove":
            return (_removed(await service.remove(cid, args.word)),)
        if args.score is not None:
            await service.set_score(cid, args.score)
            return (template(ru.STOPWORD_WEIGHT_SET.format(score=args.score)),)
        current = await service.get(cid)
        if args.operation == "weight":
            return (template(ru.STOPWORD_WEIGHT_CURRENT.format(score=current.score)),)
        return (template(ru.STOPWORD_LIST.format(
            count=len(current.words), limit=MAX_WORDS, score=current.score,
            words="\n".join(f"• {escape(word)}" for word in current.words),
        ) if current.words else ru.STOPWORD_EMPTY),)
