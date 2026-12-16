"""VK command settings using only scoped storage and shared validation policies."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from asyncio import Lock
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakKeyDictionary

from app.analysis.stopwords import DETECTOR_NAME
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
from app.services.warn_settings import parse_warn_action, parse_warn_limit
from app.utils.duration import parse_duration
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.domain.membership import is_human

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
_ADD_TEXT = {
    AddStatus.ADDED: "Стоп-слово добавлено.",
    AddStatus.DUPLICATE: "Стоп-слово уже в списке.",
    AddStatus.LIMIT: "Достигнут предел списка стоп-слов.",
}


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
        return StopwordArgs(op, score=small_number(rest[0]) if rest else None)
    raise ValueError("invalid stopword operation")


def _term(seconds: int) -> str:
    return f"{seconds} с" if seconds else "бессрочно"


def _threshold(row: Chat) -> str:
    return f"Пороги: проверка — {row.review_threshold}, блокировка — {row.block_threshold}."


def _mode(row: Chat) -> str:
    return {
        "off": "Модерация выключена.", "review": "Модерация: ручная проверка.",
        "auto": "Модерация: автоматическая в пределах доступных прав VK.",
    }.get(row.mode, "Режим модерации неизвестен.")


def _edit(row: Chat) -> str:
    action = {"ignore": "игнорировать", "reanalyze": "проверять заново", "delete": "удалять"}
    return f"Политика правок: {action.get(row.edit_policy, 'неизвестна')}. {EDIT_LIMITATION}"


def _warn(row: Chat) -> str:
    limit = row.limit_duration
    action = {
        "mute": f"локальный мут ({_term(limit or row.mute_duration)})",
        "ban": f"локальный бан ({_term(limit or row.ban_duration)})",
        "kick": "исключение из беседы",
        None: "по умолчанию: локальный мут на лимите, локальный бан сверх лимита",
    }.get(row.limit_action, "неизвестно")
    return f"Лимит предупреждений: {row.max_warnings}. Действие: {action}."


def _render_setting(name: str, row: Chat) -> str:
    if name == "dellog":
        return "Назначение журнала очищено."
    if name in {"mode", "on", "off"}:
        return f"{_mode(row)} {_threshold(row)}"
    if name == "threshold":
        return _threshold(row)
    if name == "editpolicy":
        return _edit(row)
    if name in {"warnlimit", "warnaction"}:
        return f"{_warn(row)} {_LOCAL_EFFECTS}"
    if name == "muteduration":
        return f"Срок локального мута: {_term(row.mute_duration)}."
    return f"Срок локального бана: {_term(row.ban_duration)}."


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
                conn, now, claim, (_render_setting(name, effective),),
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
                result = plan_add(current, args.word)
                text = _ADD_TEXT[result.status]
                if result.status is AddStatus.ADDED:
                    options = stopword_options(row, (*current.words, result.word), current.score)
            elif args.operation == "remove":
                word = plan_remove(current, args.word)
                text = "Стоп-слово удалено." if word else "Стоп-слово не найдено."
                if word is not None:
                    words = tuple(item for item in current.words if item != word)
                    options = stopword_options(row, words, current.score)
            else:
                assert args.operation == "weight" and args.score is not None
                options = stopword_options(row, current.words, args.score)
                text = f"Вес стоп-слов: {args.score}."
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
            "Назначение журнала очищено."
            if await store.set_log_chat(chat, None) else "Настройки беседы недоступны."
        )
    row = (
        await store.update_chat(chat, **dict(change.fields))
        if change.fields else await store.get_chat(chat)
    )
    if row is None:
        return "Настройки беседы недоступны."
    mute = f"Срок локального мута: {_term(row.mute_duration)}."
    ban = f"Срок локального бана: {_term(row.ban_duration)}."
    if name == "settings":
        log = await store.resolve_log_chat(chat)
        filters = await store.list_filters(chat)
        whitelist = await store.list_whitelist(chat)
        first = {
            "none": "без дополнительных правил",
            "review": "отправлять на проверку",
            "block": "блокировать в пределах доступных прав",
        }.get(row.first_message_action, "неизвестно")
        return "\n".join((
            _mode(row), _threshold(row), _edit(row), _warn(row), mute, ban, _LOCAL_EFFECTS,
            f"Первое наблюдаемое сообщение участника: {first}.",
            f"Назначение журнала: {log.native_peer_id if log else 'не задано'}.",
            f"Включено фильтров: {sum(item.enabled for item in filters)}. "
            f"Записей в белом списке: {len(whitelist)}.",
        ))
    return _render_setting(name, row)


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
            result = await service.add(cid, args.word)
            return (_ADD_TEXT[result.status],)
        if args.operation == "remove":
            removed = await service.remove(cid, args.word)
            return ("Стоп-слово удалено." if removed else "Стоп-слово не найдено.",)
        if args.score is not None:
            await service.set_score(cid, args.score)
        current = await service.get(cid)
        weight = f"Вес стоп-слов: {current.score}."
        if args.operation == "weight":
            return (weight,)
        return (weight, *current.words) if current.words else (f"Стоп-слов нет. {weight}",)
