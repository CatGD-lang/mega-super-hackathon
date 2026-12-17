"""Recognize and dispatch VK commands without running Telegram handlers."""

from __future__ import annotations

import re
import unicodedata
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from functools import lru_cache
from html import escape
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
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopedStore, ScopeError, UserRef
from app.middlewares.throttle import DEFAULT_INTERVAL, DEFAULT_MAX_KEYS
from app.services.branding import DEFAULT_NAME, normalize_name
from app.services.chat_rules import CLEAR_WORDS, RULES_MAX_LENGTH, normalize_text, render_rules_html
from app.services.reports import normalize_report_reason
from app.services.review import DEFAULT_REVIEW_TTL
from app.services.staff import AUDITOR, MODERATOR, parse_role
from app.services.warn_settings import WarnActionError
from app.texts import labels, lockdown, rollback, ru
from app.texts import queue as queue_text
from app.texts import rating as rating_text
from app.utils.duration import DurationError, DurationRangeError, parse_duration
from app.vk.domain.presentation import date as _date
from app.vk.domain.presentation import member_card, template
from app.vk.domain.presentation import plain as _plain
from app.vk.domain.settings import (
    SETTINGS_COMMANDS,
    SettingsChange,
    StopwordArgs,
    apply_setting,
    apply_stopword,
    parse_setting,
    parse_stopword,
    stopword_usage,
)
from app.vk.transport.events import CHAT_BASE, IncomingMessage, Quote

UNAVAILABLE = "Команда не подключена в этом режиме работы бота."
EFFECT_DISABLED = (
    "Действие не включено для этой беседы VK. Проверьте привязку к организации "
    "и допуски SHIELD_VK_MODERATION_GRANTS в настройках запуска бота."
)
STREAM_UNAVAILABLE = "VK не подтвердил непрерывность событий беседы. Действие не применено."
NOT_FOUND = "Не удалось определить участника в этой беседе."
ACCESS_DENIED = ru.ADMIN_ONLY
GROUP_ONLY = ru.GROUP_ONLY
PRIVATE_ONLY = ru.PRIVATE_ONLY
MAX_OUTPUT = 4096
MAX_USER = 2**52 - 1
PAGE_SIZE = 10
EXPORT_ROW_LIMIT = 5000
REASON_MAX = 200
_VERDICTS = {"allow": "разрешено", "review": "нужна проверка", "block": "блокировка"}
HIDDEN = CommandSpec("change_name", access=Access.ADMIN, scope=Scope.PRIVATE, args="<имя>")
LINK_CHAT = CommandSpec(
    # Router verifies native VK chat authority specifically for this command.
    "linkchat", scope=Scope.GROUP, args="<номер организации>",
    summary="Подключить беседу к организации на сайте и начать запись в ленту",
    example="/linkchat 3",
)
_WORDS = {
    word.casefold(): spec
    for spec in (*implemented_commands(), HIDDEN, LINK_CHAT) for word in spec.words
}
ROLE_LABELS = {MODERATOR: ru.ROLE_MODERATOR, AUDITOR: ru.ROLE_AUDITOR}
_NICK = re.compile(r"@[a-zA-Z0-9_]{1,32}")
_MENTION = re.compile(r"\[id([0-9]{1,16})\|[^\[\]\r\n]+\]", re.IGNORECASE | re.ASCII)
_DURATION_TOKEN = re.compile(r"(?:[0-9]+[a-zа-яё]+)+", re.IGNORECASE)
_THROTTLES: WeakKeyDictionary[ScopedStore, OrderedDict[tuple[int, int], float]] = (
    WeakKeyDictionary()
)
_VK_SYNTAX = {
    "setlog": ("<VK peer ID беседы>", "/setlog 2000000042"),
    "wl": ("[list | add/remove [VK ID или @ник]]", "/wl add -12345"),
}
_VK_SUMMARIES = {
    "id": ru.COMMAND_SUMMARIES["id"].replace("Telegram ID", "VK ID"),
    "mute": "Локальный мут: удалять новые сообщения после публикации",
    "ban": "Исключить и локально отслеживать возврат",
    "unmute": "Снять локальный запрет писать",
    "unban": "Снять локальную блокировку",
    "ro": "Удалять новые сообщения неадминистраторов после публикации",
    "kickall": "Режим рейда для наблюдаемых вступлений",
    "pin": "Закрепить сообщение без гарантии тихого режима",
    "npin": "Закрепить сообщение без гарантии уведомления",
    "unpin": "Снять текущее закрепление; без ответа на сообщение",
    "unpinall": "Снять все закрепления можно только в клиенте VK",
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
    scope = _peer_scope(chat)
    specs = list(visible_commands(access, scope=scope))
    if scope is LINK_CHAT.scope:
        specs.append(LINK_CHAT)
    blocks = []
    for title, low, high in ((ru.HELP_TITLE, Access.ALL, Access.ALL),
                             (ru.HELP_STAFF, Access.AUDITOR, Access.MODERATOR),
                             (ru.HELP_ADMIN, Access.ADMIN, Access.ADMIN)):
        lines = []
        for spec in specs:
            if not low <= spec.access <= high:
                continue
            syntax = _VK_SYNTAX.get(spec.name, (ru.HELP_ARGS.get(spec.name, spec.args), ""))[0]
            command = f"/{spec.name} {escape(syntax)}" if syntax else f"/{spec.name}"
            summary = _VK_SUMMARIES.get(
                spec.name, ru.COMMAND_SUMMARIES.get(spec.name, spec.summary),
            )
            line = ru.HELP_LINE.format(command=command, summary=escape(summary))
            if spec.ru:
                line += ru.HELP_SYNONYMS.format(words=", ".join(spec.ru))
            lines.append(line)
        if lines:
            blocks.append("\n".join((title, *lines)))
    blocks.append(ru.HELP_PREFIXES)
    if scope is LINK_CHAT.scope and access >= Access.ADMIN:
        blocks.append(ru.HELP_ADMIN_TAIL.replace("Добавьте бота в группу",
                                                "Добавьте сообщество бота в беседу VK")
                      + "\nПривяжите беседу через /linkchat. Для действий нужны допуски VK.")
    return (template("\n\n".join(blocks)),)


def _usage(spec: CommandSpec) -> Reply:
    syntax, example = _syntax(spec)
    return ((f"Использование: /{spec.name} {syntax}".rstrip()
              + (f". Пример: {example}" if example else "")),)


def _invalid(match: CommandMatch, event: IncomingMessage, exc: ValueError) -> Reply:
    name = match.spec.name
    messages = {
        "check": ru.CHECK_USAGE, "mode": ru.MODE_INVALID.format(mode=escape(match.raw)),
        "threshold": ru.THRESHOLD_INVALID if len(match.raw.split()) == 2 else ru.THRESHOLD_USAGE,
        "muteduration": ru.DURATION_USAGE, "banduration": ru.DURATION_USAGE,
        "editpolicy": ru.EDITPOLICY_INVALID.format(value=escape(match.raw)),
        "warnlimit": ru.WARNLIMIT_INVALID, "lastlog": ru.LASTLOG_USAGE,
        "ro": lockdown.BAD_DURATION, "kickall": lockdown.BAD_DURATION,
        "queue": queue_text.QUEUE_BAD_PAGE, "case": queue_text.CASE_USAGE,
        "dm": ru.MANUAL_DM_NEEDS_REPLY, "report": ru.REPORT_NEED_REPLY,
        "pin": ru.PIN_NEED_REPLY, "npin": ru.PIN_NEED_REPLY,
        "unmuteall": rollback.ROLLBACK_MUTE_USAGE, "unbanall": rollback.ROLLBACK_BAN_USAGE,
        "rollback": rollback.ROLLBACK_USAGE,
        "un": ru.UN_USAGE.replace("Telegram ID", "VK ID").replace(
            " и не распространяется на запрещённые ссылки", " в этой беседе VK",
        ).format(minutes=5),
        "staffadd": ru.STAFF_ADD_USAGE.replace("Telegram ID", "VK ID"),
        "staffdel": ru.STAFF_DEL_USAGE.replace("Telegram ID", "VK ID"),
        "wl": ru.WL_USAGE.replace("Telegram ID", "VK ID"),
        "export": queue_text.EXPORT_USAGE.format(max_days=90),
        "rating": rating_text.USAGE.format(platform="VK"),
        "ratingsettings": rating_text.SETTINGS_USAGE,
        "setrules": (ru.SETRULES_TOO_LONG.format(length=len(match.raw), limit=RULES_MAX_LENGTH)
                     if len(match.raw) > RULES_MAX_LENGTH else ru.SETRULES_BAD_HTML),
    }
    if name in {"pin", "npin", "dm"} and event.reply is not None and match.raw:
        return _usage(match.spec)
    if isinstance(exc, WarnActionError):
        return (template(exc.text),)
    if name == "stopword":
        return (stopword_usage(match.raw),)
    if name in {"mute", "ban"} and isinstance(exc, DurationError):
        text = (ru.MANUAL_DURATION_RANGE if isinstance(exc, DurationRangeError) else
                ru.MANUAL_BAD_DURATION.format(value=escape(match.raw[:100])))
        return (template(text),)
    if name in {"mute", "ban", "warn", "kick", "unmute", "unban", "unwarn"}:
        return (ru.MANUAL_NO_TARGET.replace("Telegram ID", "VK ID"),)
    if name in messages:
        return (template(messages[name]),)
    return _usage(match.spec)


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
                raise DurationError("missing unit")
            reason = " ".join(raw[match.start():].split())[:REASON_MAX]
            break
    duration = parse_duration(" ".join(durations)) if durations else None
    target = quote or chosen
    if target is None:
        raise ValueError("target required")
    return SanctionArgs(target, duration, reason)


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
    if name == LINK_CHAT.name:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
            raise ValueError("organization ID required")
        return int(raw)
    if name == "setlog":
        if not re.fullmatch(r"[0-9]{1,19}", raw):
            raise ValueError("conversation peer required")
        peer = int(raw)
        if not CHAT_BASE < peer <= 2**63 - 1 or peer == chat.native_peer_id:
            raise ValueError("different conversation required")
        return peer
    if name == "setrules":
        if not raw:
            return ""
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


def lastlog_entry(event_id: int, created: int, verdict: str, score: int,
                  reason: str | None, action: str) -> str:
    return ru.LASTLOG_ENTRY.format(
        event_id=event_id, time=_date(created), verdict=_VERDICTS.get(verdict, "нет данных"),
        score=score, reason=escape(_reason(reason)), action=escape(_action(action)),
    )


def render_lastlog(entries: list[str]) -> Reply:
    return render_plain((template(ru.LASTLOG.format(events="\n\n".join(entries))),)
                        if entries else (ru.LASTLOG_EMPTY,))


def render_check(verdict: Verdict) -> Reply:
    """Render a dry-run verdict, without input text, matched fragments or rule codes."""
    rules = [
        ru.CHECK_RULE.format(title=escape(_reason(finding.rule_id, finding.category.value)),
                             score=finding.score)
        for finding in verdict.findings[:12]
    ]
    if (more := len(verdict.findings) - len(rules)) > 0:
        rules.append(ru.CHECK_MORE_RULES.format(count=more))
    lines = [template(ru.CHECK_RESULT.format(
        action=_VERDICTS[verdict.action.value], score=verdict.score,
        categories=escape(", ".join(labels.category_label(c.value) for c in verdict.categories))
        or "не выявлены", rules="\n".join(rules) or ru.CHECK_EMPTY_RULES,
    ))]
    if verdict.degraded:
        lines.append("Часть проверок недоступна.")
    return render_plain(lines)


async def _stats(chat: ChatRef, store: ScopedStore) -> Reply:
    mode, verdicts, warnings, rules = await store.chat_statistics(chat, now=int(time()))
    return (template(ru.STATS.format(
        mode=labels.MODES.get(mode, "не распознан"), total=sum(verdicts.values()),
        warnings=warnings, allow=verdicts.get("allow", 0), review=verdicts.get("review", 0),
        block=verdicts.get("block", 0),
        rules="\n".join(ru.STATS_RULE.format(reason=escape(_reason(rule)), count=count)
                        for rule, count in rules) or "Нет записей с указанной причиной.",
    )),)


async def _queue(page: int, chat: ChatRef, store: ScopedStore) -> Reply:
    count, page, cases = await store.open_reviews(
        chat, page=page, page_size=PAGE_SIZE, after=time() - DEFAULT_REVIEW_TTL,
    )
    if not count:
        return (queue_text.QUEUE_EMPTY,)
    pages = (count + PAGE_SIZE - 1) // PAGE_SIZE
    rows = [queue_text.QUEUE_LINE.format(
        id=row.id, author=f"VK ID {row.user_id}" if row.user_id else queue_text.CASE_NO_AUTHOR,
        when=_date(row.created_at), score=row.score, rules=escape(_reason(row.rule_id)),
    ) for row in cases]
    return (template("\n".join((queue_text.QUEUE_TITLE.format(total=count, page=page, pages=pages),
                                 *rows, queue_text.QUEUE_FOOTER))),)


async def _status(
    target: UserRef, chat: ChatRef, store: ScopedStore, *, name: str, self_view: bool,
) -> Reply:
    now = int(time())
    seen = await store.get_user(chat, target)
    warnings = await store.count_warnings(chat, target, now=now)
    active = await store.active_punishments(chat, target, kinds=("mute", "ban"), now=now)
    settings = await store.get_chat(chat)
    return tuple(member_card(
        _display(seen.full_name) if seen else "", target.user_id,
        (seen.joined_at or seen.first_seen) if seen else None, warnings,
        settings.max_warnings if settings else 0,
        [(p.kind, p.until) for p in active],
        command=name, self_view=self_view,
    ))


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
            return (ru.WL_EMPTY,)
        return (template(ru.WL_LIST.format(count=len(rows), users="\n".join(
            ru.WL_ENTRY.format(user_id=item.user_id) for item in rows
        ))),)
    # find_user only returns the newest match, not a confirmed unique identity.
    if isinstance(args.target, NickTarget):
        return None
    if args.target is None:
        return (NOT_FOUND,)
    if args.operation == "add":
        added = await store.add_whitelist(
            chat, args.target, actor=UserRef("vk", event.native_author_id),
        )
        text = ru.WL_ADDED if added else ru.WL_EXISTS
        return (template(text.format(user_id=args.target.user_id)),)
    removed = await store.remove_whitelist(chat, args.target)
    text = ru.WL_REMOVED if removed else ru.WL_NOT_FOUND
    return (template(text.format(user_id=args.target.user_id)),)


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
        return (template(ru.PONG),)
    if name == "id":
        result = [template(ru.ID.replace("Telegram", "VK").replace("ID чата:", "VK peer ID:")
                           .format(chat_id=event.native_peer_id, user_id=event.native_author_id,
                                   chat_type="личная переписка" if chat.peer_kind == "dm" else
                                   "беседа"))]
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
        return render_lastlog([
            lastlog_entry(row.id, row.created_at, row.verdict, row.score, row.rule_id, row.action)
            for row in rows
        ])
    if name == "queue":
        assert isinstance(args, int)
        return await _queue(args, chat, store)
    if name == "staff":
        members = await store.list_staff(chat)
        rows = [ru.STAFF_ENTRY.format(who=f"VK ID {member.user_id}",
                                    role=ROLE_LABELS.get(member.role, "неизвестная роль"))
                for member in members]
        text = ru.STAFF_LIST.format(members="\n".join(rows)) if rows else ru.STAFF_EMPTY
        return (template(text.replace("Администраторы Telegram", "Администраторы VK")),)
    if isinstance(args, TargetArgs):
        if name == "wl":
            return await _whitelist(args, event, chat, store)
        if name in {"staffadd", "staffdel"}:
            return await _staff(name, args, event, chat, store)
        if name in {"me", "status"}:
            ref = args.target or UserRef("vk", event.native_author_id)
            target = await _lookup(ref, chat, store)
            return (await _status(target, chat, store, name=name, self_view=args.target is None)
                    if target else (NOT_FOUND,))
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
            return (rating_text.DISABLED,)
        if enabled is not True:
            return (UNAVAILABLE,)
    try:
        parsed = parse_arguments(match, event, chat)
    except ValueError as exc:
        return render_plain(_invalid(match, event, exc))
    args = parsed.args
    if (resolve_nickname is not None and isinstance(args, (TargetArgs, SanctionArgs))
            and isinstance(args.target, NickTarget)):
        target = await resolve_nickname(chat, args.target.username)
        if target is None:
            if parsed.name in {"mute", "ban", "warn", "kick", "unmute", "unban", "unwarn"}:
                return (template(ru.MANUAL_UNKNOWN_USERNAME.replace("Telegram ID", "VK ID").format(
                    username=escape(f"@{args.target.username}"),
                )),)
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
            return (queue_text.CASE_NOT_FOUND.format(id=parsed.args),)
        # Never read incident text here. The hook may deliver it to an authenticated
        # DM, but its return value is deliberately not relayed to the source peer.
        if command_effect is not None:
            await command_effect(parsed, event, chat)
        if row.action.endswith("_pending"):
            state = "действие ещё не подтверждено"
        elif row.action.endswith("_unknown"):
            state = "результат действия не подтверждён"
        elif row.action.endswith("_failed"):
            state = "действие не выполнено"
        elif row.action.startswith("manual:"):
            state = queue_text.CASE_STATUS_REVIEWED
        elif row.action == "review":
            state = queue_text.CASE_STATUS_OPEN
        else:
            state = queue_text.CASE_STATUS_AUTO
        return render_plain((template("\n".join((
            queue_text.CASE_TITLE.format(id=row.id, when=_date(row.created_at)),
            queue_text.CASE_AUTHOR.format(author=f"VK ID {row.user_id}" if row.user_id else
                                          queue_text.CASE_NO_AUTHOR),
            queue_text.CASE_VERDICT.format(verdict=_VERDICTS.get(row.verdict, "нет данных"),
                                           score=row.score),
            queue_text.CASE_RULES.format(rules=escape(_reason(row.rule_id))),
            queue_text.CASE_ACTION.format(action=escape(_action(row.action))),
            queue_text.CASE_STATUS.format(status=state),
            *([queue_text.CASE_READ_ONLY] if access < Access.MODERATOR else []),
        ))),))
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
