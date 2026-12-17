"""Единый реестр команд: имена, синонимы, права, справка, меню и документация.

Каждая команда — одна запись ``CommandSpec`` в ``COMMANDS``. Из реестра
строятся:

- фильтр aiogram: префиксы ``/ ! .``, регистр не важен, ``/cmd@имя_бота``;
- регистрация хендлеров (``bind_commands`` — единственное место, где
  командам назначаются фильтры);
- ``/help`` по уровню вызывающего (``render_help``);
- меню Telegram для ``set_my_commands`` — только латинские имена;
- ``docs/COMMANDS.md`` (``render_markdown``, скрипт ``scripts/gen_commands_doc.py``).

Реализованная команда (``implemented=True``) обязана иметь хендлер,
зарегистрированный декоратором ``@handler("имя")``. Запланированные
команды (``planned(...)``, ``implemented=False``, хендлера нет) хранят
имя, синонимы и права следующих фаз: ни в роутер, ни в ``/help``, ни в
меню, ни в документацию они не попадают.

Как добавить команду:

1. Запись в ``COMMANDS`` (для запланированной — замени ``planned`` на
   ``CommandSpec``, остальные поля уже заполнены).
2. Функция-хендлер в ``app/handlers/commands.py`` с ``@handler("имя")``.
3. ``.venv/Scripts/python.exe scripts/gen_commands_doc.py``.

Права по ``access`` и ``scope`` проверяет шлюз
``app.middlewares.command_gate``, уровень вызывающего определяет
``app.filters.roles.resolve_access``.
"""

from __future__ import annotations

import html
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllChatAdministrators,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
)

from app.texts import ru

PREFIXES = "/!."
# Ключ флага хендлера: по нему шлюз команд находит запись реестра.
SPEC_FLAG = "command_spec"
# Русский синоним: одно слово строчными буквами; ~8 букв — ориентир, 12 — потолок.
RU_WORD = re.compile(r"[а-яё]{1,12}")
LATIN_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")

Handler = Callable[..., Awaitable[Any]]


class Access(IntEnum):
    """Уровни доступа по возрастанию: старший уровень включает младшие.

    AUDITOR — только чтение (статистика, журнал, диагностика).
    """

    ALL = 0
    AUDITOR = 10
    MODERATOR = 20
    ADMIN = 30


class Scope(str, Enum):
    """Где команда работает."""

    ANY = "any"
    GROUP = "group"
    PRIVATE = "private"


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """Описание одной команды.

    ``name`` — латинское имя (единственное, что попадает в меню Telegram),
    ``ru`` — русские синонимы (фильтр, справка, документация).
    """

    name: str
    ru: tuple[str, ...] = ()
    access: Access = Access.ALL
    summary: str = ""
    args: str = ""
    example: str = ""
    scope: Scope = Scope.ANY
    implemented: bool = True

    @property
    def words(self) -> tuple[str, ...]:
        """Все написания: имя и русские синонимы."""
        return (self.name, *self.ru)

    @property
    def handler(self) -> Handler | None:
        """Хендлер из ``@handler``; у запланированной команды всегда None."""
        return HANDLERS.get(self.name)

    def build_filter(self) -> Command:
        """Фильтр aiogram: ``/name``, ``!синоним``, ``.NAME``, ``/name@bot``."""
        return Command(*self.words, prefix=PREFIXES, ignore_case=True)


def planned(name: str, **fields: Any) -> CommandSpec:
    """Команда следующей фазы: описана, но без хендлера (``implemented=False``)."""
    return CommandSpec(name, implemented=False, **fields)


G = Scope.GROUP
ALL, AUD, MOD, ADM = Access.ALL, Access.AUDITOR, Access.MODERATOR, Access.ADMIN

COMMANDS: tuple[CommandSpec, ...] = (
    # --- Реализованные ----------------------------------------------------
    CommandSpec(
        "start",
        ru=("старт",),
        summary="приветствие и версия",
        example="/start",
    ),
    CommandSpec(
        "help",
        ru=("помощь", "справка"),
        summary="команды, доступные тебе",
        example="!помощь",
    ),
    CommandSpec(
        "ping",
        ru=("пинг",),
        summary="проверка связи",
        example=".пинг",
    ),
    CommandSpec(
        "id",
        ru=("айди",),
        summary="ID чата и пользователя",
        example="!айди",
    ),
    CommandSpec(
        "rating",
        ru=("рейтинг",),
        summary="локальный и общий рейтинг нарушений",
        args="<@username или ID> (или ответом)",
        example="/rating @user",
        scope=G,
    ),
    CommandSpec(
        "ratingsettings",
        ru=("настрейтинг",),
        access=ADM,
        summary="настройки показа рейтинга в чате",
        args="[lookup|join on|off]",
        example="/ratingsettings join on",
        scope=G,
    ),
    CommandSpec(
        "check",
        ru=("проверка",),
        access=AUD,
        summary="проверить текст без отправки",
        args="<текст>",
        example="!проверка дешёвые подписчики",
    ),
    CommandSpec(
        "stats",
        ru=("статистика", "стата"),
        access=AUD,
        summary="статистика чата",
        example="!стата",
    ),
    CommandSpec(
        "settings",
        ru=("настройки",),
        access=AUD,
        summary="все настройки чата",
        example=".настройки",
        scope=G,
    ),
    CommandSpec(
        "lastlog",
        ru=("журнал",),
        access=AUD,
        summary="последние события модерации",
        args="[1-20]",
        example="!журнал 10",
    ),
    CommandSpec(
        "wl",
        ru=("белый",),
        access=MOD,
        summary="белый список пользователей",
        args="[add/remove] [@username или user_id]",
        example="/wl add @user",
        scope=G,
    ),
    CommandSpec(
        "mode",
        ru=("режим",),
        access=ADM,
        summary="режим модерации чата",
        args="[off/review/auto]",
        example=".режим auto",
        scope=G,
    ),
    CommandSpec(
        "on",
        ru=("вкл",),
        access=ADM,  # как у /mode: это его синоним
        summary="включить модерацию (режим review)",
        example="!вкл",
        scope=G,
    ),
    CommandSpec(
        "off",
        ru=("выкл",),
        access=ADM,  # как у /mode: это его синоним
        summary="выключить модерацию (режим off)",
        example="!выкл",
        scope=G,
    ),
    CommandSpec(
        "threshold",
        ru=("порог",),
        access=ADM,
        summary="пороги review/block",
        args="[review block]",
        example="/threshold 30 70",
        scope=G,
    ),
    CommandSpec(
        "muteduration",
        ru=("срокмута",),
        access=ADM,
        summary="срок мута по умолчанию",
        args="[срок/0]",
        example="/muteduration 2h",
        scope=G,
    ),
    CommandSpec(
        "banduration",
        ru=("срокбана",),
        access=ADM,
        summary="срок бана по умолчанию",
        args="[срок/0]",
        example="/banduration 1d",
        scope=G,
    ),
    CommandSpec(
        "editpolicy",
        ru=("правки",),
        access=ADM,
        summary="что делать с правкой сообщения",
        args="[ignore/reanalyze/delete]",
        example="/editpolicy reanalyze",
        scope=G,
    ),
    # --- Запланированные: Фаза 2 и далее, хендлеров пока нет ---------------
    # --- Ручная модерация (app/handlers/manual.py) -------------------------
    CommandSpec(
        "mute",
        ru=("мут",),
        access=MOD,
        summary="ограничить участника (без срока — бессрочно)",
        args="[срок] [цель] [причина]",
        example="ответом: !мут 2h спам; !мут @ник 1д",
        scope=G,
    ),
    CommandSpec(
        "unmute",
        ru=("размут",),
        access=MOD,
        summary="вернуть участнику права чата по умолчанию",
        args="[цель]",
        example="ответом: !размут",
        scope=G,
    ),
    CommandSpec(
        "ban",
        ru=("бан",),
        access=MOD,
        summary="забанить участника (без срока — навсегда)",
        args="[срок] [цель] [причина]",
        example="ответом: !бан реклама; !бан 1w @ник",
        scope=G,
    ),
    CommandSpec(
        "unban",
        ru=("разбан",),
        access=MOD,
        summary="разбанить участника",
        args="[цель]",
        example="!разбан 123456789",
        scope=G,
    ),
    CommandSpec(
        "kick",
        ru=("кик",),
        access=MOD,
        summary="исключить участника без бана (можно сразу вернуться)",
        args="[цель] [причина]",
        example="ответом: !кик",
        scope=G,
    ),
    CommandSpec(
        "warn",
        ru=("варн",),
        access=MOD,
        summary="выдать предупреждение (на лимите — мера чата)",
        args="[цель] [причина]",
        example="ответом: !варн флуд",
        scope=G,
    ),
    CommandSpec(
        "unwarn",
        ru=("анварн",),
        access=MOD,
        summary="снять все активные предупреждения",
        args="[цель]",
        example="ответом: !анварн",
        scope=G,
    ),
    CommandSpec(
        "dm",
        ru=("дел",),
        access=MOD,
        summary="удалить сообщение из ответа и саму команду",
        example="ответом: !дел",
        scope=G,
    ),
    CommandSpec(
        "report",
        ru=("репорт", "жалоба"),
        access=ALL,
        summary="пожаловаться на сообщение модераторам",
        args="[причина]",
        example="ответом: !репорт спам",
        scope=G,
    ),
    CommandSpec(
        "pin",
        ru=("закреп",),
        access=MOD,
        summary="закрепить сообщение без уведомления",
        example="ответом: !закреп",
        scope=G,
    ),
    CommandSpec(
        "npin",
        ru=("нзакреп",),
        access=MOD,
        summary="закрепить сообщение с уведомлением участников",
        example="ответом: .нзакреп",
        scope=G,
    ),
    CommandSpec(
        "unpin",
        ru=("откреп",),
        access=MOD,
        summary="открепить сообщение из ответа или последнее",
        example="!откреп",
        scope=G,
    ),
    CommandSpec(
        "unpinall",
        ru=("открепвсе",),
        access=MOD,
        summary="открепить все сообщения",
        example="!открепвсе",
        scope=G,
    ),
    CommandSpec(
        "warnlimit",
        ru=("варнлимит",),
        access=ADM,
        summary="сколько предупреждений до наказания",
        args="[число]",
        example="!варнлимит 3",
        scope=G,
    ),
    CommandSpec(
        "warnaction",
        ru=("варнэкшн",),
        access=ADM,
        summary="что делать при лимите предупреждений",
        args="[mute/kick/ban/default] [срок]",
        example="!варнэкшн mute 2h",
        scope=G,
    ),
    CommandSpec(
        "unmuteall",
        ru=("размутвсех",),
        access=ADM,
        summary="снять муты, выданные ботом за последний срок",
        args="<срок>",
        example="!размутвсех 2h",
        scope=G,
    ),
    CommandSpec(
        "unbanall",
        ru=("разбанвсех",),
        access=ADM,
        summary="разбанить забаненных ботом за последний срок",
        args="<срок>",
        example="!разбанвсех 1d",
        scope=G,
    ),
    CommandSpec(
        "rollback",
        ru=("откат",),
        access=ADM,
        summary="снять муты и баны, выданные ботом за последний срок",
        args="<срок>",
        example="!откат 1d",
        scope=G,
    ),
    CommandSpec(
        "ro",
        ru=("тишина",),
        access=MOD,
        summary="режим тишины: писать могут только администраторы",
        args="[время]",
        example="!тишина 30м",
        scope=G,
    ),
    CommandSpec(
        "rooff",
        ru=("тишинаоткл",),
        access=MOD,
        summary="выключить режим тишины",
        example="!тишинаоткл",
        scope=G,
    ),
    CommandSpec(
        "kickall",
        ru=("рейд",),
        access=ADM,
        summary="режим рейда: исключать всех новых участников",
        args="[время]",
        example="!рейд 15м",
        scope=G,
    ),
    CommandSpec(
        "kickalloff",
        ru=("рейдстоп",),
        access=ADM,
        summary="выключить режим рейда",
        example="!рейдстоп",
        scope=G,
    ),
    CommandSpec(
        "stopword",
        ru=("стопслово",),
        access=MOD,
        summary="стоп-слова чата",
        args="[add/del/list/weight] <слово>",
        example="!стопслово add казино",
        scope=G,
    ),
    CommandSpec(
        "un",
        ru=("иммунитет",),
        access=MOD,
        summary="иммунитет участнику на 5 минут",
        args="[цель]",
        example="ответом: !иммунитет",
        scope=G,
    ),
    CommandSpec(
        "staff",
        ru=("штат",),
        access=ADM,
        summary="список сотрудников чата",
        example="!штат",
        scope=G,
    ),
    CommandSpec(
        "staffadd",
        ru=("назначить",),
        access=ADM,
        summary="назначить сотрудника",
        args="<auditor/moderator> [user_id]",
        example="ответом: !назначить moderator",
        scope=G,
    ),
    CommandSpec(
        "staffdel",
        ru=("уволить",),
        access=ADM,
        summary="снять сотрудника с должности",
        args="[user_id]",
        example="ответом: !уволить",
        scope=G,
    ),
    CommandSpec(
        "rules",
        ru=("правила",),
        access=ALL,
        summary="правила чата",
        example="!правила",
        scope=G,
    ),
    CommandSpec(
        "setrules",
        ru=("правка",),
        access=MOD,
        summary="задать правила чата",
        args="<текст/off>",
        example="!правка 1. Без рекламы",
        scope=G,
    ),
    CommandSpec(
        "me",
        ru=("я",),
        access=ALL,
        summary="предупреждения и статус в чате",
        args="[цель]",
        example="!я",
        scope=G,
    ),
    CommandSpec(
        "status",
        ru=("статус",),
        access=AUD,
        summary="данные участника: вход, варны, наказания",
        args="<цель>",
        example="!статус @user",
        scope=G,
    ),
    CommandSpec(
        "setlog",
        ru=("лог",),
        access=MOD,
        summary="назначить канал журнала",
        args="<chat_id/@канал>",
        example="!лог -1001234567890",
        scope=G,
    ),
    CommandSpec(
        "testlog",
        ru=("логтест",),
        access=MOD,
        summary="отправить пробную запись в канал журнала",
        example="!логтест",
        scope=G,
    ),
    CommandSpec(
        "dellog",
        ru=("логудал",),
        access=MOD,
        summary="отвязать канал журнала",
        example="!логудал",
        scope=G,
    ),
    CommandSpec(
        "queue",
        ru=("очередь",),
        access=AUD,
        summary="сообщения на проверке",
        example="!очередь",
        scope=G,
    ),
    CommandSpec(
        "case",
        ru=("случай",),
        access=AUD,
        summary="подробности события модерации",
        args="<id>",
        example="!случай 15",
        scope=G,
    ),
    CommandSpec(
        "export",
        ru=("экспорт",),
        access=ADM,
        summary="выгрузить журнал событий в файл",
        args="[дней]",
        example="!экспорт 7",
        scope=G,
    ),
)

REGISTRY: dict[str, CommandSpec] = {spec.name: spec for spec in COMMANDS}

# Хендлеры реализованных команд; наполняются декоратором ``@handler``.
HANDLERS: dict[str, Handler] = {}

ACCESS_LABELS = {
    Access.ALL: "все",
    Access.AUDITOR: "аудитор (чтение)",
    Access.MODERATOR: "модератор",
    Access.ADMIN: "админ",
}

SCOPE_LABELS = {
    Scope.ANY: "везде",
    Scope.GROUP: "группа",
    Scope.PRIVATE: "личка",
}


def check_registry(commands: Iterable[CommandSpec]) -> None:
    """Ошибки реестра ловим при импорте, а не по жалобе пользователя.

    Имена уникальны и латинские; синонимы — одно русское слово строчными
    буквами, не повторяются и не пересекаются ни с чьим именем или синонимом.
    """
    seen: dict[str, str] = {}
    for spec in commands:
        if not LATIN_NAME.fullmatch(spec.name):
            raise ValueError(f"имя команды не латиница: {spec.name!r}")
        if not 0 <= len(spec.ru) <= 2:
            raise ValueError(f"/{spec.name}: нужно 0-2 русских синонима, а не {len(spec.ru)}")
        for word in spec.words:
            if word != word.lower():
                raise ValueError(f"/{spec.name}: слово {word!r} не в нижнем регистре")
        for word in spec.ru:
            if not RU_WORD.fullmatch(word):
                raise ValueError(f"/{spec.name}: синоним {word!r} — не одно русское слово")
        for word in spec.words:
            if word in seen:
                raise ValueError(f"слово {word!r} занято командами /{seen[word]} и /{spec.name}")
            seen[word] = spec.name


check_registry(COMMANDS)


def get_spec(name: str) -> CommandSpec:
    """Запись реестра по латинскому имени; KeyError — опечатка в коде."""
    return REGISTRY[name]


def implemented_commands() -> tuple[CommandSpec, ...]:
    """Команды с подключённым хендлером: только они видны пользователям."""
    return tuple(spec for spec in COMMANDS if spec.implemented)


def handler(name: str) -> Callable[[Handler], Handler]:
    """Декоратор: привязать хендлер к реализованной команде реестра.

    Саму функцию он не меняет, поэтому её можно вызывать напрямую в тестах.
    """

    def decorate(func: Handler) -> Handler:
        spec = REGISTRY.get(name)
        if spec is None:
            raise ValueError(f"команды /{name} нет в реестре")
        if not spec.implemented:
            raise ValueError(f"/{name} помечена planned: сначала сделай её implemented")
        if name in HANDLERS:
            raise ValueError(f"у /{name} уже есть хендлер")
        HANDLERS[name] = func
        return func

    return decorate


def bind_commands(router: Router, handlers: Mapping[str, Handler] | None = None) -> None:
    """Зарегистрировать хендлеры строго по реестру — других регистраций команд нет.

    Каждая команда получает фильтр из реестра и флаг ``SPEC_FLAG``, по
    которому шлюз проверяет права. Реализованная команда без хендлера или
    хендлер без реализованной команды — ошибка сборки, а не тихо
    пропавшая команда. ``handlers`` нужен тестам; по умолчанию берётся
    всё, что зарегистрировано через ``@handler``.
    """
    table = HANDLERS if handlers is None else handlers
    names = {spec.name for spec in implemented_commands()}
    missing = sorted(names - set(table))
    unknown = sorted(set(table) - names)
    if missing or unknown:
        raise ValueError(f"реестр и хендлеры расходятся: нет хендлера {missing}, лишние {unknown}")
    for spec in implemented_commands():
        router.message.register(table[spec.name], spec.build_filter(), flags={SPEC_FLAG: spec})


def scope_of(chat_type: str) -> Scope:
    """Тип чата Telegram -> область действия команд."""
    return Scope.PRIVATE if chat_type == "private" else Scope.GROUP


def visible_commands(
    access: Access,
    *,
    scope: Scope | None = None,
) -> tuple[CommandSpec, ...]:
    """Реализованные команды, доступные уровню; ``scope`` — только для этого типа чата."""
    return tuple(
        spec
        for spec in implemented_commands()
        if spec.access <= access and (scope is None or spec.scope in (Scope.ANY, scope))
    )


def _help_line(spec: CommandSpec) -> str:
    command = f"/{spec.name}"
    if spec.args:
        args = ru.HELP_ARGS.get(spec.name, spec.args)
        command = f"{command} {html.escape(args)}"
    line = ru.HELP_LINE.format(command=command, summary=html.escape(_telegram_summary(spec)))
    if spec.ru:
        line += ru.HELP_SYNONYMS.format(words=", ".join(spec.ru))
    return line


def _telegram_summary(spec: CommandSpec) -> str:
    return ru.COMMAND_SUMMARIES.get(spec.name, spec.summary)


def render_help(access: Access, *, chat_type: str = "supergroup") -> str:
    """Справка для уровня: обычный участник, сотрудник или админ."""
    sections = [
        (ru.HELP_TITLE, Access.ALL, Access.ALL),
        (ru.HELP_STAFF, Access.AUDITOR, Access.MODERATOR),
        (ru.HELP_ADMIN, Access.ADMIN, Access.ADMIN),
    ]
    visible = visible_commands(access, scope=scope_of(chat_type))
    blocks: list[str] = []
    for title, low, high in sections:
        specs = [spec for spec in visible if low <= spec.access <= high]
        if specs:
            blocks.append("\n".join([title, *(_help_line(spec) for spec in specs)]))
    blocks.append(ru.HELP_PREFIXES)
    if access >= Access.ADMIN:
        blocks.append(ru.HELP_ADMIN_TAIL)
    return "\n\n".join(blocks)


def menu_commands(access: Access, *, scope: Scope | None = None) -> list[BotCommand]:
    """Меню Telegram: только латинские имена, без русских синонимов."""
    return [
        BotCommand(command=spec.name, description=_telegram_summary(spec))
        for spec in visible_commands(access, scope=scope)
    ]


async def publish_bot_commands(bot: Bot) -> None:
    """Обновить меню: всем — общие команды, админам групп и личке — свои.

    Ходит в сеть; вызывается только при запуске polling.
    """
    await bot.set_my_commands(menu_commands(Access.ALL), scope=BotCommandScopeDefault())
    await bot.set_my_commands(
        menu_commands(Access.ADMIN, scope=Scope.GROUP),
        scope=BotCommandScopeAllChatAdministrators(),
    )
    await bot.set_my_commands(
        menu_commands(Access.ADMIN, scope=Scope.PRIVATE),
        scope=BotCommandScopeAllPrivateChats(),
    )


def _md_code(text: str) -> str:
    return f"`{text.replace('|', '/')}`" if text else "—"


def render_markdown() -> str:
    """Текст ``docs/COMMANDS.md``; тест сверяет файл с этой функцией."""
    lines = [
        "# Команды бота",
        "",
        "Файл генерируется из реестра `app/commands.py` командой",
        "`.venv/Scripts/python.exe scripts/gen_commands_doc.py` — не правь его вручную:",
        "`tests/test_command_registry.py` сверяет его с реестром. В таблице только",
        "реализованные команды.",
        "",
        "## Префиксы и регистр",
        "",
        "Команду можно начать с `/`, `!` или `.`: `/stats`, `!стата` и `.статистика` —",
        "одна и та же команда. Регистр не важен (`!MODE` = `/mode`), формат",
        "`/команда@имя_бота` тоже работает. Русские синонимы работают с теми же тремя",
        "префиксами, без префикса — нет. В меню Telegram попадают только латинские",
        "имена; русские синонимы и префиксы `!` `.` бот видит, когда privacy mode",
        "выключен (это нужно и для модерации, см. `docs/BOTFATHER.md`).",
        "",
        "Неизвестная команда (`!что-то`) остаётся без ответа и проверяется модерацией",
        "как обычное сообщение. Команды обычных участников тоже проходят модерацию,",
        "команды сотрудников и админов — нет.",
        "",
        "## Права",
        "",
        "| Уровень | Кто |",
        "|---|---|",
        "| все | любой участник |",
        "| аудитор (чтение) | сотрудник только с правом просмотра; пока — администраторы чата |",
        "| модератор | сотрудник, применяющий меры; пока — администраторы чата |",
        "| админ | администратор или владелец чата; в личке — сам пользователь |",
        "",
        "Старший уровень включает младшие. Бот бесплатный для всех: платных функций",
        "и ограничений по тарифам нет.",
        "",
        "## Команды",
        "",
        "| Команда | Синонимы | Аргументы | Права | Где | Описание | Пример |",
        "|---|---|---|---|---|---|---|",
    ]
    for spec in implemented_commands():
        synonyms = ", ".join(spec.ru) or "—"
        lines.append(
            f"| `/{spec.name}` | {synonyms} | {_md_code(spec.args)} "
            f"| {ACCESS_LABELS[spec.access]} | {SCOPE_LABELS[spec.scope]} "
            f"| {spec.summary} | {_md_code(spec.example)} |"
        )
    return "\n".join(lines) + "\n"
