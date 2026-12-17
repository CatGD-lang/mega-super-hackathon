"""Recognize and dispatch VK commands without running Telegram handlers."""

from __future__ import annotations

import re
import unicodedata
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import lru_cache
from time import monotonic, time
from weakref import WeakKeyDictionary

from app.analysis.base import Verdict
from app.analysis.rules import Ruleset, load_ruleset
from app.commands import (
    PREFIXES,
    Access,
    CommandSpec,
    Scope,
    implemented_commands,
    visible_commands,
)
from app.db.contract.models import Event
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopedStore, ScopeError, UserRef
from app.middlewares.throttle import DEFAULT_INTERVAL, DEFAULT_MAX_KEYS
from app.services.branding import DEFAULT_NAME, normalize_name
from app.services.chat_rules import CLEAR_WORDS, normalize_text, render_rules_html
from app.services.reports import normalize_report_reason
from app.services.review import DEFAULT_REVIEW_TTL
from app.services.staff import AUDITOR, MODERATOR, parse_role
from app.texts import ru
from app.utils.duration import parse_duration
from app.vk.domain.settings import (
    SETTINGS_COMMANDS,
    SettingsChange,
    StopwordArgs,
    apply_setting,
    apply_stopword,
    parse_setting,
    parse_stopword,
)
from app.vk.transport.events import CHAT_BASE, IncomingMessage, Quote

UNAVAILABLE = "Эта операция пока недоступна в VK."
NOT_FOUND = "Не удалось определить участника в этой беседе."
ACCESS_DENIED = "У вас нет прав на это действие в чате."
GROUP_ONLY = "Эта команда работает в группе. Отправьте её там."
PRIVATE_ONLY = "Эта команда работает только в личной переписке с ботом."
MAX_OUTPUT = 4096
MAX_USER = 2**52 - 1
PAGE_SIZE = 10
EXPORT_ROW_LIMIT = 5000
REASON_MAX = 200
_VERDICTS = {"allow": "разрешено", "review": "нужна проверка", "block": "блокировка"}
HIDDEN = CommandSpec("change_name", access=Access.ADMIN, scope=Scope.PRIVATE, args="<имя>")
_WORDS = {
    word.casefold(): spec for spec in (*implemented_commands(), HIDDEN) for word in spec.words
}
ROLE_LABELS = {MODERATOR: ru.ROLE_MODERATOR, AUDITOR: ru.ROLE_AUDITOR}
_NICK = re.compile(r"@[a-zA-Z0-9_]{1,32}")
_MENTION = re.compile(r"\[id([0-9]{1,16})\|[^\[\]\r\n]+\]", re.IGNORECASE | re.ASCII)
_DURATION_TOKEN = re.compile(r"(?:[0-9]+[a-zа-яё]+)+", re.IGNORECASE)
_VK_MARKUP = re.compile(r"\[(?=[^\[\]\n|]{1,255}\|[^\[\]\n]+\])")
_THROTTLES: WeakKeyDictionary[ScopedStore, OrderedDict[tuple[int, int], float]] = (
    WeakKeyDictionary()
)
_VK_SYNTAX = {
    "setlog": ("<VK peer ID беседы>", "/setlog 2000000042"),
    "wl": ("[list | add/remove [VK ID или @ник]]", "/wl add -12345"),
}
_VK_SUMMARIES = {
    "stats": "Сводка событий и активных варнов в этой беседе",
    "queue": "Открытые случаи проверки в этой беседе",
    "settings": "Доступные настройки беседы VK",
    "mute": "Локальный мут: удалять новые сообщения после публикации",
    "ban": "Исключить и локально отслеживать возврат",
    "ro": "Удалять новые сообщения неадминистраторов после публикации",
    "kickall": "Режим рейда для наблюдаемых вступлений",
    "pin": "Закрепить сообщение без гарантии тихого режима",
    "npin": "Закрепить сообщение без гарантии уведомления",
    "setlog": "Назначить проверенную беседу VK для журнала",
    "testlog": "Отправить пробное сообщение в беседу журнала",
    "export": "Выгрузить журнал CSV в разрешённую личную переписку",
}


@dataclass(frozen=True, slots=True)
class CommandMatch:
    spec: CommandSpec
    raw: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class NickTarget:
    username: str


Target = UserRef | NickTarget


@dataclass(frozen=True, slots=True)
class TargetArgs:
    target: Target | None = None
    operation: str | None = None
    member_hint: bool = field(default=False, compare=False, kw_only=True)


@dataclass(frozen=True, slots=True)
class MessageArgs:
    target: MessageRef | None = None
    reason: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class SanctionArgs:
    target: Target
    duration: int | None = None
    reason: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class RatingSetting:
    key: str | None = None
    enabled: bool | None = None


@dataclass(frozen=True, slots=True)
class ExportArgs:
    seconds: int
    row_limit: int = EXPORT_ROW_LIMIT


Arguments = (
    SettingsChange | StopwordArgs | TargetArgs | MessageArgs | SanctionArgs
    | RatingSetting | ExportArgs | int | str | None
)
Reply = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    spec: CommandSpec
    args: Arguments = field(repr=False)

    @property
    def name(self) -> str:
        return self.spec.name


PortalStart = Callable[[IncomingMessage, ChatRef], Awaitable[Reply | None]]
CommandEffect = Callable[[ParsedCommand, IncomingMessage, ChatRef], Awaitable[Reply | None]]
RatingLookup = Callable[[IncomingMessage, ChatRef], Awaitable[bool | None]]
ResolveNickname = Callable[[ChatRef, str], Awaitable[UserRef | None]]


def match_command(text: str, shortname: str | None = None) -> CommandMatch | None:
    parts = text.split(maxsplit=1)
    if not parts or parts[0][0] not in PREFIXES:
        return None
    name, at, suffix = parts[0][1:].partition("@")
    if at and (not suffix or not shortname or suffix.casefold() != shortname.casefold()):
        return None
    spec = _WORDS.get(name.casefold())
    return CommandMatch(spec, parts[1].strip() if len(parts) == 2 else "") if spec else None


def _peer_scope(chat: ChatRef) -> Scope:
    return Scope.PRIVATE if chat.peer_kind == "dm" else Scope.GROUP


def _is_human(user_id: int) -> bool:
    return type(user_id) is int and 0 < user_id < CHAT_BASE


def _syntax(spec: CommandSpec) -> tuple[str, str]:
    return _VK_SYNTAX.get(spec.name, (spec.args, spec.example))


def _help(access: Access, chat: ChatRef) -> Reply:
    lines = ["Команды VK", f"Префиксы: {' '.join(PREFIXES)}. Регистр не важен."]
    for spec in visible_commands(access, scope=_peer_scope(chat)):
        syntax, example = _syntax(spec)
        names = ", ".join(f"/{word}" for word in spec.words)
        command = f"{names} {syntax}" if syntax else names
        summary = _VK_SUMMARIES.get(spec.name, spec.summary)
        lines.append(f"{command} — {summary}" + (f". Пример: {example}" if example else ""))
    return ("\n".join(lines),)


def _usage(spec: CommandSpec) -> Reply:
    syntax, example = _syntax(spec)
    return ((f"Использование: /{spec.name} {syntax}".rstrip()
             + (f". Пример: {example}" if example else "")),)


def _admit(event: IncomingMessage, store: ScopedStore) -> bool:
    recent = _THROTTLES.setdefault(store, OrderedDict())
    key = event.native_peer_id, event.native_author_id
    now = monotonic()
    previous = recent.get(key)
    if previous is not None and now - previous < DEFAULT_INTERVAL:
        return False
    recent[key] = now
    recent.move_to_end(key)
    while len(recent) > DEFAULT_MAX_KEYS:
        recent.popitem(last=False)
    return True


def _reply(event: IncomingMessage) -> Quote | None:
    quote = event.reply
    return quote if quote is not None and quote.native_peer_id == event.native_peer_id else None


def _reply_target(event: IncomingMessage, *, signed: bool = False) -> UserRef | None:
    quote = _reply(event)
    if quote is not None and (_is_human(quote.native_author_id) or (
        signed and type(quote.native_author_id) is int and -MAX_USER <= quote.native_author_id < 0
    )):
        return UserRef("vk", quote.native_author_id)
    return None


def _target(raw: str, *, signed: bool = False, min_digits: int = 1) -> Target:
    # VK exposes this notation as text, not a verified entity. Only the numeric
    # ID is a hint; effect hooks must verify it just like a typed numeric ID.
    mention = _MENTION.fullmatch(raw)
    if mention:
        raw = mention[1]
        min_digits = 1
    if _NICK.fullmatch(raw):
        return NickTarget(raw[1:])
    sign = "-?" if signed else ""
    if re.fullmatch(rf"{sign}[0-9]{{{min_digits},16}}", raw):
        uid = int(raw)
        if 0 < abs(uid) <= MAX_USER:
            return UserRef("vk", uid)
    raise ValueError("invalid target")


def _choose_target(
    raw: str, event: IncomingMessage, *, optional: bool = False, signed: bool = False,
) -> Target | None:
    explicit = _target(raw, signed=signed) if raw else None
    result = _reply_target(event, signed=signed) or explicit
    if result is None and not optional:
        raise ValueError("target required")
    return result


def _manual(name: str, raw: str, event: IncomingMessage) -> SanctionArgs:
    quote = _reply_target(event)
    chosen: Target | None = None
    spans = re.finditer(r"\[id[0-9]{1,16}\|[^\[\]\r\n]+\]|\S+", raw, re.IGNORECASE)
    durations: list[str] = []
    reason = ""
    for match in spans:
        word = match[0]
        if name in {"mute", "ban"} and _DURATION_TOKEN.fullmatch(word):
            durations.append(word)
        elif quote is None and chosen is None and (
            word.startswith(("@", "[")) or re.fullmatch(r"[0-9]{5,}", word)
        ):
            chosen = _target(word, min_digits=5)
        else:
            if name in {"mute", "ban"} and word.isdecimal() and len(word) < 5:
                raise ValueError("missing unit")
            reason = " ".join(raw[match.start():].split())[:REASON_MAX]
            break
    target = quote or chosen
    if target is None:
        raise ValueError("target required")
    return SanctionArgs(target, parse_duration(" ".join(durations)) if durations else None, reason)


def _message_args(name: str, raw: str, event: IncomingMessage, chat: ChatRef) -> MessageArgs:
    quote = _reply(event)
    if event.reply is not None and (quote is None or quote.cmid is None or quote.cmid <= 0):
        raise ValueError("unconfirmed reply")
    message = MessageRef(chat, quote.cmid) if quote and quote.cmid is not None else None
    if name != "unpin" and message is None:
        raise ValueError("reply required")
    if name == "report":
        return MessageArgs(message, normalize_report_reason(raw))
    if raw:
        raise ValueError("unexpected arguments")
    return MessageArgs(message)


def _decimal(raw: str, *, max_digits: int, truncate: bool = False) -> int:
    if not raw.isdecimal() or (not truncate and len(raw) > max_digits):
        raise ValueError("invalid decimal")
    return int(raw[:max_digits])


def parse_arguments(match: CommandMatch, event: IncomingMessage, chat: ChatRef) -> ParsedCommand:
    name, raw = match.spec.name, match.raw
    return ParsedCommand(match.spec, _arguments(name, raw, event, chat))


def _arguments(name: str, raw: str, event: IncomingMessage, chat: ChatRef) -> Arguments:
    if name in SETTINGS_COMMANDS:
        return parse_setting(name, raw)
    if name == "stopword":
        return parse_stopword(raw)
    if name == "rating":
        target = _choose_target(raw, event)
        return TargetArgs(target, member_hint=(
            _reply_target(event) is not None or _MENTION.fullmatch(raw) is not None
        ))
    if name in {"me", "status", "staffdel", "un", "unwarn", "unmute", "unban"}:
        return TargetArgs(_choose_target(raw, event, optional=name == "me"))
    if name == "staffadd":
        # Locate a standalone role token outside a mention's display label.
        for token in re.finditer(r"\[id[0-9]{1,16}\|[^\[\]\r\n]+\]|\S+", raw, re.IGNORECASE):
            if role := parse_role(token[0]):
                rest = f"{raw[:token.start()].strip()} {raw[token.end():].strip()}".strip()
                return TargetArgs(_choose_target(rest, event), role)
        raise ValueError("staff role required")
    if name == "wl":
        parts = raw.split(maxsplit=1)
        if not parts or [part.lower() for part in parts] == ["list"]:
            return TargetArgs(operation="list")
        op = parts[0].lower()
        if op in {"add", "remove"}:
            return TargetArgs(_choose_target(parts[1] if len(parts) == 2 else "", event,
                                             signed=True), op)
        raise ValueError("whitelist operation required")
    if name == "ratingsettings":
        if not raw:
            return RatingSetting()
        key, value = raw.lower().split()
        if key in {"lookup", "join"} and value in {"on", "off"}:
            return RatingSetting(key, value == "on")
        raise ValueError("invalid rating switch")
    if name in {"mute", "ban", "kick", "warn"}:
        return _manual(name, raw, event)
    if name in {"report", "dm", "pin", "npin", "unpin"}:
        return _message_args(name, raw, event, chat)
    if name in {"unmuteall", "unbanall", "rollback", "ro", "kickall"}:
        if not raw and name in {"ro", "kickall"}:
            return 3600 if name == "kickall" else None
        return parse_duration(raw)
    if name == "lastlog":
        return max(1, min(20, _log_limit(raw)))
    if name == "queue":
        return _decimal(raw.split()[0], max_digits=6, truncate=True) if raw else 1
    if name == "case":
        if not raw:
            raise ValueError("event id required")
        return _decimal(raw.split()[0].removeprefix("#"), max_digits=18)
    if name == "export":
        if not raw:
            return ExportArgs(7 * 86400)
        seconds = (_decimal(raw, max_digits=4) * 86400 if raw.isdecimal() else parse_duration(raw))
        if not 0 < seconds <= 90 * 86400:
            raise ValueError("invalid export period")
        return ExportArgs(seconds)
    if name == "setlog":
        if not re.fullmatch(r"[0-9]{1,19}", raw):
            raise ValueError("conversation peer required")
        peer = int(raw)
        if not CHAT_BASE < peer <= 2**63 - 1 or peer == chat.native_peer_id:
            raise ValueError("different conversation required")
        return peer
    if name == "setrules":
        if raw.lower() in CLEAR_WORDS:
            return None
        body = normalize_text(raw)
        render_rules_html(body)  # Shared validation only; never send Telegram HTML.
        return body
    if name == HIDDEN.name:
        return normalize_name(raw)
    if name == "check" and raw:
        return raw
    if raw or name == "check":
        raise ValueError("unexpected or missing arguments")
    return None


def _log_limit(raw: str) -> int:
    if not raw:
        return 5
    if not raw.isdecimal():
        raise ValueError("invalid decimal")
    # Normalize Unicode decimal zeros before stripping leading zeros.
    digits = "".join(str(unicodedata.decimal(ch)) for ch in raw).lstrip("0")
    return int(digits or "0") if len(digits) <= 2 else 20


def _plain(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "".join(
        ch for ch in text if ch in "\n\u200d" or not unicodedata.category(ch).startswith("C")
    )
    return _VK_MARKUP.sub("［", text)


def _clusters(text: str) -> Iterator[str]:
    """Keep combining marks, emoji modifiers, flags and ZWJ sequences together."""
    cluster = ""
    for ch in text:
        cp = ord(ch)
        joins = (unicodedata.category(ch).startswith("M") or ch == "\u200d"
                 or cluster.endswith("\u200d") or 0x1F3FB <= cp <= 0x1F3FF
                 or (0x1F1E6 <= cp <= 0x1F1FF and len(cluster) == 1
                     and 0x1F1E6 <= ord(cluster) <= 0x1F1FF))
        if cluster and not joins:
            yield cluster
            cluster = ""
        cluster += ch
    if cluster:
        yield cluster


def render_plain(lines: Iterable[str]) -> Reply:
    """Page at newlines where possible, enforcing the UTF-16 budget."""
    text = _plain("\n".join(lines)).strip()
    result: list[str] = []
    current: list[str] = []
    units = 0
    last_break = 0
    for part in _clusters(text):
        width = len(part.encode("utf-16-le")) // 2
        if width > MAX_OUTPUT:
            part, width = "…", 1
        if units + width > MAX_OUTPUT:
            cut = last_break or len(current)
            result.append("".join(current[:cut]).rstrip("\n"))
            current = current[cut:]
            units = len("".join(current).encode("utf-16-le")) // 2
            last_break = 0
            if units + width > MAX_OUTPUT:
                result.append("".join(current))
                current, units = [], 0
        current.append(part)
        units += width
        if part == "\n":
            last_break = len(current)
    return tuple(page for page in (*result, "".join(current)) if page.strip())


def _date(value: int | None) -> str:
    if value is not None:
        try:
            return datetime.fromtimestamp(value, UTC).strftime("%d.%m.%Y %H:%M UTC")
        except (OverflowError, OSError, ValueError):
            pass
    return "нет данных"


def _display(value: str, limit: int = 100) -> str:
    return " ".join(_plain(value).split())[:limit]


def _action(value: str) -> str:
    vk = {
        "none": "без действий", "keep": "оставить сообщение", "delete": "удалить сообщение",
        "warn": "предупредить автора", "kick": "исключить из беседы",
        "mute": "локальный мут", "ban": "локальный бан", "unmute": "снять локальный мут",
        "unban": "снять локальный бан", "lockdown:ro": "включить локальную тишину",
        "lockdown:rooff": "выключить локальную тишину",
        "unwarn": "снять предупреждения", "report": "передать жалобу модераторам",
        "pin": "закрепить сообщение", "unpin": "открепить сообщение",
        "dm": "удалено сообщение из ответа", "dm_command": "удалена команда",
        "dm_pending": "удаление сообщения в очереди",
        "dm_command_pending": "удаление команды в очереди",
        "dm_failed": "бот не удалил сообщение", "dm_command_failed": "бот не удалил команду",
        "dm_unknown": "удаление сообщения не подтверждено",
        "dm_command_unknown": "удаление команды не подтверждено",
        "staff:added": "назначить в штат", "staff:changed": "сменить роль в штате",
        "staff:remove": "снять роль в штате",
        "un": "выдать иммунитет", "unmuteall": "завершить локальные муты за период",
        "unbanall": "завершить локальные баны за период",
        "rollback": "завершить локальные меры за период",
    }
    return ", ".join(vk.get(part, "другое действие")
                     for part in value.removeprefix("manual:").split("+"))


@lru_cache(maxsize=1)
def _ruleset() -> Ruleset:
    return load_ruleset()


def _reason(code: str | None, category: str = "") -> str:
    known = {
        "user_report": "жалоба на сообщение", "manual": "решение модератора",
        "chat_stopword": "стоп-слово беседы", "staff_added": "назначение в штат",
        "staff_changed": "смена роли в штате", "staff_remove": "снятие роли в штате",
    }
    if not code:
        return "не указана"
    if code in known:
        return known[code]
    ruleset = _ruleset()
    if rule := ruleset.by_id.get(code):
        return rule.title
    if code.startswith("classifier_"):
        category = code.removeprefix("classifier_")
    info = ruleset.categories.get(category.upper())
    return info.label if info else "другая причина"


def _entry(row: Event) -> str:
    verdict = _VERDICTS.get(row.verdict, "неизвестный результат")
    return f"#{row.id} · {_date(row.created_at)} · {verdict} ({row.score}) · {_action(row.action)}"


def render_check(verdict: Verdict) -> Reply:
    """Render a dry-run verdict, without input text, matched fragments or rule codes."""
    action = _VERDICTS.get(verdict.action.value, "неизвестный результат")
    lines = [f"Пробная проверка: {action} ({verdict.score})."]
    if verdict.degraded:
        lines.append("Часть проверок недоступна.")
    lines.extend(
        f"• {_reason(finding.rule_id, finding.category.value)} ({finding.score})"
        for finding in verdict.findings[:12]
    )
    if len(verdict.findings) > 12:
        lines.append(f"Других срабатываний: {len(verdict.findings) - 12}.")
    return render_plain(lines)


async def _stats(chat: ChatRef, store: ScopedStore) -> Reply:
    mode, verdicts, warnings, rules = await store.chat_statistics(chat, now=int(time()))
    label = {"off": "выключена", "review": "ручная проверка", "auto": "автоматическая"}
    return (
        f"Модерация: {label.get(mode, 'неизвестно')}. Событий: {sum(verdicts.values())}.",
        *(f"{label.capitalize()}: {verdicts.get(key, 0)}" for key, label in _VERDICTS.items()),
        f"Активные предупреждения: {warnings}.",
        "Частые причины:",
        *(f"{_reason(rule)} — {count}" for rule, count in rules),
    )


async def _queue(page: int, chat: ChatRef, store: ScopedStore) -> Reply:
    count, page, cases = await store.open_reviews(
        chat, page=page, page_size=PAGE_SIZE, after=time() - DEFAULT_REVIEW_TTL,
    )
    if not count:
        return ("Нет открытых случаев в этой беседе.",)
    pages = (count + PAGE_SIZE - 1) // PAGE_SIZE
    return (f"Очередь {page}/{pages} · {count} случаев", *map(_entry, cases))


async def _status(target: UserRef, chat: ChatRef, store: ScopedStore) -> Reply:
    now = int(time())
    seen = await store.get_user(chat, target)
    name = _display(seen.full_name) if seen else ""
    warnings = await store.count_warnings(chat, target, now=now)
    recent = await store.list_warnings(chat, target, limit=500, now=now)
    active = await store.active_punishments(chat, target, kinds=("mute", "ban"), now=now)
    history = await store.list_punishments(chat, target, limit=5)
    role = await store.get_staff_role(chat, target)
    immune = await store.immunity_until(chat, target, now=now)
    settings = await store.get_chat(chat)
    warning_limit = f" из {settings.max_warnings}" if settings is not None else ""
    result = [
        f"{name + ' · ' if name else ''}VK ID: {target.user_id}",
        f"Вступление: {_date(seen.joined_at if seen else None)}",
        f"Впервые замечен: {_date(seen.first_seen if seen else None)}",
        f"Последнее наблюдение: {_date(seen.last_seen if seen else None)}",
        f"Роль в штате: {ROLE_LABELS.get(role, 'нет')}",
        f"Активные предупреждения: {warnings}{warning_limit}",
        *(f"• {_date(w.created_at)} · до {_date(w.expires_at) if w.expires_at else 'отмены'}"
          for w in recent),
    ]
    if warnings > len(recent):
        result.append(f"В списке показано {len(recent)} последних предупреждений.")
    result.extend((f"Активные локальные меры: {len(active)}", *(
        f"• {_action(p.kind)} · до {_date(p.until) if p.until else 'отмены'}" for p in active
    )))
    if history:
        result.extend(("Последние меры (до 5):", *(
            f"• {_date(p.created_at)} · {_action(p.kind)}" for p in history
        )))
    if immune is not None:
        result.append(f"Иммунитет до: {_date(immune)}")
    return tuple(result)


async def _lookup(target: Target | None, chat: ChatRef, store: ScopedStore) -> UserRef | None:
    if isinstance(target, NickTarget):
        seen = await store.find_user(chat, target.username)
        return UserRef("vk", seen.user_id) if seen and _is_human(seen.user_id) else None
    return target


async def _whitelist(
    args: TargetArgs, event: IncomingMessage, chat: ChatRef, store: ScopedStore,
) -> Reply | None:
    if args.operation == "list":
        rows = await store.list_whitelist(chat)
        if not rows:
            return ("Белый список пуст.",)
        return ("Белый список VK (ID авторов):", *(f"• {item.user_id}" for item in rows))
    # find_user only returns the newest match, not a confirmed unique identity.
    if isinstance(args.target, NickTarget):
        return None
    if args.target is None:
        return (NOT_FOUND,)
    if args.operation == "add":
        added = await store.add_whitelist(
            chat, args.target, actor=UserRef("vk", event.native_author_id),
        )
        return ("Автор добавлен в белый список." if added else "Автор уже в белом списке.",)
    removed = await store.remove_whitelist(chat, args.target)
    return ("Автор удалён из белого списка." if removed else "Автора нет в белом списке.",)


async def _staff(
    name: str, args: TargetArgs, event: IncomingMessage, chat: ChatRef, store: ScopedStore,
) -> Reply | None:
    if isinstance(args.target, NickTarget):
        return None
    target = args.target
    if target is None or not _is_human(target.user_id):
        return (NOT_FOUND,)
    if name == "staffadd":
        if target != _reply_target(event) and await store.get_user(chat, target) is None:
            return (NOT_FOUND,)
        assert args.operation is not None
        result = await store.set_staff_role(chat, target, args.operation,
                                            actor=UserRef("vk", event.native_author_id))
        if result == "same":
            return ("У участника уже есть эта роль.",)
        action, reason = f"staff:{result}", f"staff_{result}"
        text = f"VK ID {target.user_id}: {ROLE_LABELS[args.operation]}."
    else:
        if not await store.remove_staff(chat, target):
            return ("У участника нет роли в штате.",)
        action, reason = "staff:remove", "staff_remove"
        text = f"Роль VK ID {target.user_id} в штате снята. Права VK не изменены."
    await store.add_event(chat, verdict="allow", user=target, action=action, rule_id=reason)
    return (text,)


async def _local(
    parsed: ParsedCommand, event: IncomingMessage, chat: ChatRef, store: ScopedStore,
) -> Reply | None:
    name, args = parsed.name, parsed.args
    if isinstance(args, SettingsChange):
        return (await apply_setting(name, args, chat, store),)
    if isinstance(args, StopwordArgs):
        return await apply_stopword(args, chat, store)
    if name == "ping":
        return ("На связи.",)
    if name == "id":
        result = [f"VK peer ID: {event.native_peer_id}", f"Ваш VK ID: {event.native_author_id}"]
        reply = _reply(event)
        if reply is not None:
            result.append(f"VK ID автора ответа: {reply.native_author_id}")
            if reply.cmid is not None:
                result.append(f"Номер сообщения в беседе: {reply.cmid}")
        return tuple(result)
    if name == "stats":
        return await _stats(chat, store)
    if name == "lastlog":
        assert isinstance(args, int)
        rows = await store.recent_events(chat, limit=args)
        return ("Журнал беседы:", *map(_entry, rows)) if rows else ("Журнал пуст.",)
    if name == "queue":
        assert isinstance(args, int)
        return await _queue(args, chat, store)
    if name == "staff":
        members = await store.list_staff(chat)
        if not members:
            return ("В штате пока никого нет.",)
        return (
            "Штат беседы:",
            *(f"• VK ID {member.user_id}: {ROLE_LABELS.get(member.role, 'неизвестная роль')}"
              for member in members),
        )
    if isinstance(args, TargetArgs):
        if name == "wl":
            return await _whitelist(args, event, chat, store)
        if name in {"staffadd", "staffdel"}:
            return await _staff(name, args, event, chat, store)
        if name in {"me", "status"}:
            ref = args.target or UserRef("vk", event.native_author_id)
            target = await _lookup(ref, chat, store)
            return await _status(target, chat, store) if target else (NOT_FOUND,)
    return None


async def dispatch_command(
    event: IncomingMessage, chat: ChatRef, store: ScopedStore, *, access: Access,
    shortname: str | None = None, portal_start: PortalStart | None = None,
    command_effect: CommandEffect | None = None, rating_lookup: RatingLookup | None = None,
    local_write: CommandEffect | None = None, authorize_owner: RatingLookup | None = None,
    resolve_nickname: ResolveNickname | None = None,
) -> Reply | None:
    """None hands off to detection; an empty tuple consumes without a text reply.

    Hooks return plain text for the originating peer, or None if not wired.
    Effect hooks independently verify target, capabilities and authorisation;
    never return private incident text or export content to the source peer.
    Rating additionally needs a lookup preflight before parsing the target.
    The hidden rename hook additionally needs async authorize_owner(event, chat).
    """
    match = match_command(event.text, shortname)
    if match is None:
        return None
    if (
        not isinstance(event, IncomingMessage) or chat.platform != "vk"
        or type(event.bot_id) is not int
        or event.bot_id != store.bot_id or event.bot_id != chat.bot_id
        or type(event.native_peer_id) is not int or event.native_peer_id != chat.native_peer_id
        or event.chat_id is not None and (
            type(event.chat_id) is not int or event.chat_id != chat.chat_id
        )
        or not _is_human(event.native_author_id)
    ):
        return ()
    if chat.peer_kind == "dm" and chat.native_peer_id != event.native_author_id:
        return ()
    if chat.peer_kind == "conversation" and event.native_peer_id <= CHAT_BASE:
        return ()
    try:
        resolved = await store.resolve_chat(event.native_peer_id)
    except ScopeError:
        return ()
    if resolved != chat:
        return ()
    if not _admit(event, store):
        return ()
    spec = match.spec
    if spec.scope is not Scope.ANY and spec.scope is not _peer_scope(chat):
        return (PRIVATE_ONLY if spec.scope is Scope.PRIVATE else GROUP_ONLY,)
    if access < spec.access:
        return (ACCESS_DENIED,)
    if spec is HIDDEN:
        authorize = authorize_owner or getattr(command_effect, "authorize_owner", None)
        if not callable(authorize) or await authorize(event, chat) is not True:
            return (ACCESS_DENIED,)
    if spec.name == "rating":
        lookup_enabled = rating_lookup or getattr(command_effect, "rating_lookup_enabled", None)
        enabled = await lookup_enabled(event, chat) if callable(lookup_enabled) else None
        if enabled is False:
            return ("Запрос рейтинга в этой беседе выключен.",)
        if enabled is not True:
            return (UNAVAILABLE,)
    try:
        parsed = parse_arguments(match, event, chat)
    except ValueError:
        usage = _usage(spec)
        if spec.name == "setrules" and not match.raw and command_effect is not None:
            status = await command_effect(ParsedCommand(spec, ""), event, chat)
            return render_plain(usage + (status or ()))
        return render_plain(usage)
    args = parsed.args
    if (resolve_nickname is not None and isinstance(args, (TargetArgs, SanctionArgs))
            and isinstance(args.target, NickTarget)):
        target = await resolve_nickname(chat, args.target.username)
        if target is None:
            return (NOT_FOUND,)
        parsed = replace(parsed, args=replace(args, target=target))
    if parsed.name == "help":
        return render_plain(_help(access, chat))
    if parsed.name == "start":
        reply = await portal_start(event, chat) if portal_start is not None else None
        if reply is None:
            reply = (f"{DEFAULT_NAME} — бот модерации VK. Команды: /help.",)
            if chat.peer_kind == "dm":
                reply += (f"Ваш VK ID: {event.native_author_id}. Панель пока недоступна.",)
        return render_plain(reply)
    if parsed.name == "case":
        assert isinstance(parsed.args, int)
        try:
            row = await store.get_event(chat, parsed.args)
        except ScopeError:
            return ()
        if row is None:
            return ("Случай не найден в этой беседе.",)
        # Never read incident text here. The hook may deliver it to an authenticated
        # DM, but its return value is deliberately not relayed to the source peer.
        if command_effect is not None:
            await command_effect(parsed, event, chat)
        return render_plain((_entry(row), f"Причина: {_reason(row.rule_id)}."))
    try:
        reply = await local_write(parsed, event, chat) if local_write is not None else None
        if reply is None:
            reply = await _local(parsed, event, chat, store)
    except ScopeError:
        return ()
    except ValueError:
        if isinstance(parsed.args, StopwordArgs):
            return render_plain(_usage(spec))
        raise
    if reply is not None:
        return render_plain(reply)
    if command_effect is not None:
        reply = await command_effect(parsed, event, chat)
        if reply is not None:
            return render_plain(reply)
    if isinstance(parsed.args, TargetArgs) and isinstance(parsed.args.target, NickTarget):
        if parsed.name in {"wl", "staffadd", "staffdel"}:
            return ("Ник не подтверждён однозначно. Укажите VK ID или ответьте на сообщение.",)
    return (UNAVAILABLE,)
