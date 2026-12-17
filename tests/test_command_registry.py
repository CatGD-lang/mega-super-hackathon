"""Реестр команд: префиксы, регистр, синонимы, справка по ролям, меню и COMMANDS.md.

Диспетчер собирается из реестра с хендлерами-заглушками и шлюзом без сети:
роль автора задаёт тест, а ответы бота перехватывает подмена ``Message.answer``.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher, Router
from aiogram.filters import CommandObject
from aiogram.types import Chat, Message, Update, User

import app.handlers.commands as command_handlers
from app.bot import create_dispatcher
from app.commands import (
    COMMANDS,
    HANDLERS,
    LATIN_NAME,
    REGISTRY,
    RU_WORD,
    Access,
    CommandSpec,
    Scope,
    bind_commands,
    check_registry,
    get_spec,
    handler,
    implemented_commands,
    menu_commands,
    planned,
    publish_bot_commands,
    render_help,
    render_markdown,
    visible_commands,
)
from app.db.repositories import Repositories
from app.middlewares.command_gate import CommandGate
from app.middlewares.throttle import ThrottleMiddleware
from app.texts import ru
from app.utils.settings import Settings

FAKE_TOKEN = "123456789:" + "A" * 35
BOT_USERNAME = "ModBot"
CHAT_ID = -1001
USER_ID = 7
DOC_PATH = Path(__file__).resolve().parent.parent / "docs" / "COMMANDS.md"

# Эти имена запрещены: реестр не держит команд-заготовок.
FORBIDDEN_NAMES = frozenset(
    {
        "dmute",
        "pmute",
        "pban",
        "purge",
        "purge_user",
        "mute_media",
        "mute_inline",
        "mute_invite",
        "mute_pools",
    }
)
# Что точно реализовано: тест не должен молча «потерять» ядро при правке реестра.
CORE_IMPLEMENTED = frozenset(
    {"start", "help", "ping", "id", "mode", "on", "off", "check", "stats", "wl"}
    | {"settings", "threshold", "lastlog", "mute", "unmute", "ban", "unban", "kick"}
    | {"warn", "unwarn", "dm", "pin", "npin", "unpin", "unpinall", "warnlimit", "warnaction"}
)


def implemented_names() -> set[str]:
    return {spec.name for spec in COMMANDS if spec.implemented}


def planned_specs() -> list[CommandSpec]:
    """Команды без хендлера: список меняется по мере реализации фаз, не хардкодим."""
    return [spec for spec in COMMANDS if not spec.implemented]


def names_for(access: Access, chat_type: str = "supergroup") -> set[str]:
    """Независимый от ``visible_commands`` расчёт: кто что видит в справке и меню."""
    scope = Scope.PRIVATE if chat_type == "private" else Scope.GROUP
    return {
        spec.name
        for spec in COMMANDS
        if spec.implemented and spec.access <= access and spec.scope in (Scope.ANY, scope)
    }


PREFIX_LIST = ("/", "!", ".")


# --- Стенд: диспетчер из реестра без сети ----------------------------------


class Stand:
    """Диспетчер с заглушками хендлеров и «модерацией» в конце цепочки."""

    def __init__(self, bot: Bot, dispatcher: Dispatcher) -> None:
        self.bot = bot
        self.dispatcher = dispatcher
        self.role = Access.ADMIN
        self.calls: list[tuple[str, str | None]] = []
        self.moderated: list[str] = []
        self.answers: list[str] = []
        self._update_id = 0

    async def send(
        self, text: str, *, chat_type: str = "supergroup", user_id: int = USER_ID
    ) -> None:
        self._update_id += 1
        message = Message(
            message_id=self._update_id,
            date=datetime.now(UTC),
            chat=Chat(id=CHAT_ID, type=chat_type, title="Тестовый чат"),
            from_user=User(id=user_id, is_bot=False, first_name="Тест"),
            text=text,
        )
        await self.dispatcher.feed_update(
            self.bot, Update(update_id=self._update_id, message=message)
        )

    def reset(self) -> None:
        self.calls.clear()
        self.moderated.clear()
        self.answers.clear()


def make_stub(stand: Stand, name: str):
    async def stub(message: Message, command: CommandObject, access: Access) -> None:
        assert access is stand.role
        stand.calls.append((name, command.args))

    return stub


def build_stand(
    monkeypatch: pytest.MonkeyPatch,
    *,
    throttle: ThrottleMiddleware | None = None,
) -> Stand:
    bot = Bot(token=FAKE_TOKEN)
    # Без этого @имя_бота в команде потребовало бы getMe.
    bot._me = SimpleNamespace(username=BOT_USERNAME, active_usernames=None)  # type: ignore[assignment]
    dispatcher = Dispatcher()
    stand = Stand(bot, dispatcher)

    async def resolver(_bot: object, _message: Message) -> Access:
        return stand.role

    commands_router = Router(name="commands")
    commands_router.message.middleware(
        CommandGate(throttle or ThrottleMiddleware(interval=0), resolver=resolver)
    )
    bind_commands(
        commands_router, {spec.name: make_stub(stand, spec.name) for spec in implemented_commands()}
    )

    async def moderation(message: Message) -> None:
        stand.moderated.append(message.text or "")

    moderation_router = Router(name="moderation")
    moderation_router.message.register(moderation)
    dispatcher.include_router(commands_router)
    dispatcher.include_router(moderation_router)

    async def fake_answer(self: Message, text: str, **kwargs: object) -> None:
        stand.answers.append(text)

    monkeypatch.setattr(Message, "answer", fake_answer)
    return stand


@pytest_asyncio.fixture
async def stand(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Stand]:
    stand = build_stand(monkeypatch)
    try:
        yield stand
    finally:
        await stand.bot.session.close()


# --- Реестр: уникальность и состав -----------------------------------------


def test_names_and_synonyms_are_unique() -> None:
    words = [word for spec in COMMANDS for word in spec.words]
    assert len(words) == len(set(words))
    assert len({spec.name for spec in COMMANDS}) == len(COMMANDS)


def test_synonym_format() -> None:
    for spec in COMMANDS:
        assert LATIN_NAME.fullmatch(spec.name), spec.name
        assert len(spec.ru) <= 2, spec.name
        for word in spec.ru:
            assert RU_WORD.fullmatch(word), (spec.name, word)
            assert word == word.lower()
            assert " " not in word


def test_every_command_is_documented() -> None:
    for spec in COMMANDS:
        assert len(spec.summary) >= 3, spec.name
        assert spec.example, spec.name
        assert isinstance(spec.access, Access)


def test_no_placeholder_commands() -> None:
    assert not FORBIDDEN_NAMES & {spec.name for spec in COMMANDS}
    assert not FORBIDDEN_NAMES & {word for spec in COMMANDS for word in spec.words}


def test_planned_commands_registered_without_handlers() -> None:
    """Инвариант: у planned-команды нет хендлера, и в видимые команды она не попадает."""
    visible = {spec.name for spec in visible_commands(Access.ADMIN)}
    for spec in planned_specs():
        assert spec.implemented is False, spec.name
        assert spec.handler is None, spec.name
        assert spec.name not in HANDLERS, spec.name
        assert spec.name not in implemented_names(), spec.name
        assert spec.name not in visible, spec.name


def test_implemented_commands_have_handlers() -> None:
    """Инвариант: у implemented-команды есть @handler, и других хендлеров нет."""
    assert set(HANDLERS) == implemented_names()
    assert CORE_IMPLEMENTED <= implemented_names()
    for spec in implemented_commands():
        assert spec.implemented is True
        assert spec.handler is HANDLERS[spec.name], spec.name
        assert callable(spec.handler), spec.name


def test_on_off_follow_mode_access() -> None:
    mode = get_spec("mode")
    for name in ("on", "off"):
        assert get_spec(name).access is mode.access
        assert get_spec(name).scope is mode.scope


def test_check_registry_rejects_bad_entries() -> None:
    with pytest.raises(ValueError, match="занято"):
        check_registry([CommandSpec("aa", ru=("тест",)), CommandSpec("bb", ru=("тест",))])
    with pytest.raises(ValueError, match="занято"):
        check_registry([CommandSpec("aa"), CommandSpec("aa")])
    with pytest.raises(ValueError, match="не одно русское слово"):
        check_registry([CommandSpec("aa", ru=("два слова",))])
    with pytest.raises(ValueError, match="не в нижнем регистре"):
        check_registry([CommandSpec("aa", ru=("Тест",))])
    with pytest.raises(ValueError, match="не латиница"):
        check_registry([CommandSpec("команда")])
    with pytest.raises(ValueError, match="синонима"):
        check_registry([CommandSpec("aa", ru=("раз", "два", "три"))])


def test_handler_decorator_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stub() -> None: ...

    # Временная planned-запись: тест не зависит от того, какие команды ещё не готовы.
    monkeypatch.setitem(REGISTRY, "zzplanned", planned("zzplanned", summary="тест"))
    with pytest.raises(ValueError, match="нет в реестре"):
        handler("no_such_command")(stub)
    with pytest.raises(ValueError, match="planned"):
        handler("zzplanned")(stub)
    with pytest.raises(ValueError, match="уже есть"):
        handler("ping")(stub)
    assert "zzplanned" not in HANDLERS


def test_bind_commands_requires_exact_match() -> None:
    names = {spec.name for spec in implemented_commands()}
    stubs = {name: (lambda: None) for name in names}
    with pytest.raises(ValueError, match="нет хендлера"):
        bind_commands(Router(), {k: v for k, v in stubs.items() if k != "ping"})
    with pytest.raises(ValueError, match="лишние"):
        bind_commands(Router(), {**stubs, "no_such_command": lambda: None})
    if planned_specs():  # хендлер у запланированной команды — тоже расхождение
        with pytest.raises(ValueError, match="лишние"):
            bind_commands(Router(), {**stubs, planned_specs()[0].name: lambda: None})
    bind_commands(Router(), stubs)  # точное совпадение собирается без ошибок


def test_planned_helper_marks_not_implemented() -> None:
    spec = planned("zz", summary="тест")
    assert spec.implemented is False
    assert spec.handler is None


# --- Префиксы, регистр, @botname -------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "/ping",
        "!ping",
        ".ping",
        "/PING",
        "!Ping",
        ".PiNg",
        "/ping@ModBot",
        "/ping@modbot",
        "/PING@MODBOT",
        "!ping@ModBot",
        "/ping   лишние   пробелы",
    ],
)
async def test_latin_name_prefixes_case_and_mention(stand: Stand, text: str) -> None:
    await stand.send(text)
    assert [name for name, _ in stand.calls] == ["ping"]
    # Команда админа в модерацию не уходит.
    assert stand.moderated == []


async def test_args_are_passed_to_handler(stand: Stand) -> None:
    await stand.send("!MODE auto")
    await stand.send("/threshold@ModBot 30 70")
    assert stand.calls == [("mode", "auto"), ("threshold", "30 70")]


async def test_command_for_another_bot_is_ignored(stand: Stand) -> None:
    await stand.send("/ping@OtherBot")
    assert stand.calls == []
    assert stand.answers == []


async def test_every_word_works_with_every_prefix(stand: Stand) -> None:
    """Имя и все русские синонимы каждой реализованной команды — с тремя префиксами."""
    for spec in implemented_commands():
        for word in spec.words:
            for prefix in PREFIX_LIST:
                stand.reset()
                await stand.send(f"{prefix}{word}")
                assert [name for name, _ in stand.calls] == [spec.name], (prefix, word)
                await stand.send(f"{prefix}{word.upper()}")
                assert [name for name, _ in stand.calls] == [spec.name] * 2, (prefix, word)


async def test_russian_synonyms_with_mention(stand: Stand) -> None:
    await stand.send("/пинг@ModBot")
    await stand.send("!Помощь")
    assert [name for name, _ in stand.calls] == ["ping", "help"]


@pytest.mark.parametrize("text", ["пинг", "ping", "помощь", "вкл", "режим auto", "мут", "я"])
async def test_words_without_prefix_do_not_work(stand: Stand, text: str) -> None:
    await stand.send(text)
    assert stand.calls == []
    assert stand.answers == []
    assert stand.moderated == [text]


@pytest.mark.parametrize("text", ["пинг", "ping", "ПИНГ", "ping@ModBot"])
async def test_other_prefixes_do_not_work(stand: Stand, text: str) -> None:
    for prefix in ("?", "#", "\\", "-", "@", "~"):
        await stand.send(prefix + text)
    assert stand.calls == []


# --- Неизвестные команды молчат --------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "/foo",
        "!что-то",
        ".реклама t.me/spam",
        "/ping2",
        "/pingg",
        "/purge",
        "/mute_media",
        "/health",
        "/diag",
        "!здоровье",
        "!диагностика",
        ".диаг",
        "...",
        "!!!",
        ".net — круто",
    ],
)
async def test_unknown_command_is_silent(stand: Stand, text: str) -> None:
    await stand.send(text)
    assert stand.calls == []
    assert stand.answers == []
    # Но модерация текст видит: командный слой не обход фильтра.
    assert stand.moderated == [text]


def test_planned_words_are_not_routed() -> None:
    """Слова planned-команд не попадают в роутер: хендлеров ровно по implemented."""
    router = Router()
    bind_commands(router, {name: (lambda: None) for name in implemented_names()})
    assert len(router.message.handlers) == len(implemented_names())


async def test_planned_commands_are_silent(stand: Stand) -> None:
    sent = [f"!{word}" for spec in planned_specs() for word in spec.words]
    for text in sent:
        await stand.send(text)
    assert stand.calls == []
    assert stand.answers == []
    assert stand.moderated == sent


async def test_unknown_command_is_silent_for_regular_user(stand: Stand) -> None:
    stand.role = Access.ALL
    await stand.send("/foo bar")
    assert stand.answers == []
    assert stand.moderated == ["/foo bar"]


# --- Шлюз: права, модерация, антифлуд --------------------------------------


async def test_regular_user_command_is_run_and_still_moderated(stand: Stand) -> None:
    stand.role = Access.ALL
    await stand.send("/ping t.me/spam_channel")
    assert [name for name, _ in stand.calls] == ["ping"]
    assert stand.moderated == ["/ping t.me/spam_channel"]


async def test_regular_user_gets_denial_for_staff_command(stand: Stand) -> None:
    stand.role = Access.ALL
    await stand.send("!режим auto")
    assert stand.calls == []
    assert stand.answers == [ru.ADMIN_ONLY]
    assert stand.moderated == ["!режим auto"]


async def test_private_only_group_commands_are_denied(stand: Stand) -> None:
    await stand.send("!вкл", chat_type="private")
    assert stand.calls == []
    assert stand.answers == [ru.GROUP_ONLY]


async def test_staff_levels_are_hierarchical(stand: Stand) -> None:
    stand.role = Access.AUDITOR
    await stand.send("!стата")
    await stand.send("!белый")
    await stand.send("!режим")
    assert [name for name, _ in stand.calls] == ["stats"]
    assert stand.answers == [ru.ADMIN_ONLY, ru.ADMIN_ONLY]

    stand.reset()
    stand.role = Access.MODERATOR
    await stand.send("!белый")
    await stand.send("!режим")
    assert [name for name, _ in stand.calls] == ["wl"]
    assert stand.answers == [ru.ADMIN_ONLY]
    # Сотрудник в модерацию не попадает, даже если ему отказали.
    assert stand.moderated == []


async def test_throttle_window_for_regular_user(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    stand = build_stand(monkeypatch, throttle=ThrottleMiddleware(interval=5, clock=lambda: now[0]))
    try:
        stand.role = Access.ALL
        await stand.send("/ping")
        await stand.send("/ping t.me/x")
        await stand.send("текст")
        assert [name for name, _ in stand.calls] == ["ping"]
        # Модерация увидела всё: и выполненную команду, и подавленную антифлудом.
        assert stand.moderated == ["/ping", "/ping t.me/x", "текст"]
        assert stand.answers == []

        now[0] = 6.0
        await stand.send("/ping")
        assert [name for name, _ in stand.calls] == ["ping", "ping"]
    finally:
        await stand.bot.session.close()


async def test_throttled_staff_command_is_dropped_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    stand = build_stand(monkeypatch, throttle=ThrottleMiddleware(interval=5, clock=lambda: now[0]))
    try:
        await stand.send("!пинг")
        await stand.send("!пинг")
        assert [name for name, _ in stand.calls] == ["ping"]
        # Повтор команды админа не уходит в модерацию и не получает ответа.
        assert stand.moderated == []
        assert stand.answers == []
    finally:
        await stand.bot.session.close()


# --- Справка по ролям ------------------------------------------------------


def _slash_commands(text: str) -> set[str]:
    return set(re.findall(r"^/(\w+)", text, flags=re.MULTILINE))


def test_help_for_regular_user() -> None:
    text = render_help(Access.ALL)
    assert _slash_commands(text) == names_for(Access.ALL)
    assert {"start", "help", "ping", "id"} <= _slash_commands(text)
    assert ru.HELP_STAFF not in text
    assert ru.HELP_ADMIN not in text
    assert ru.HELP_ADMIN_TAIL not in text
    assert "пинг" in text


def test_help_for_staff() -> None:
    text = render_help(Access.MODERATOR)
    shown = _slash_commands(text)
    assert {"ping", "check", "stats", "lastlog", "wl", "settings"} <= shown
    assert not {"mode", "on", "off", "threshold", "warnlimit", "warnaction"} & shown
    assert {"mute", "ban", "warn", "pin"} <= shown  # меры — уровень модератора
    assert shown == names_for(Access.MODERATOR)
    assert ru.HELP_STAFF in text
    assert ru.HELP_ADMIN not in text

    auditor = _slash_commands(render_help(Access.AUDITOR))
    assert "stats" in auditor
    assert "wl" not in auditor  # изменение списка — уже не чтение
    assert not {"mute", "ban", "kick", "warn"} & auditor
    assert auditor == names_for(Access.AUDITOR)


def test_help_for_admin() -> None:
    text = render_help(Access.ADMIN)
    assert _slash_commands(text) == implemented_names() == names_for(Access.ADMIN)
    assert not {"health", "diag"} & _slash_commands(text)
    assert ru.HELP_ADMIN in text
    assert ru.HELP_ADMIN_TAIL in text
    assert "режим" in text
    assert "&lt;текст&gt;" in text  # аргументы экранируются под HTML


def test_help_differs_by_role() -> None:
    texts = {render_help(role) for role in Access}
    assert len(texts) == len(Access)


def test_help_in_private_hides_group_only_commands() -> None:
    shown = _slash_commands(render_help(Access.ADMIN, chat_type="private"))
    assert {"check", "stats", "lastlog"} <= shown
    assert not {"mode", "settings", "wl", "threshold", "on", "off", "mute", "ban"} & shown
    assert shown == names_for(Access.ADMIN, "private")


def test_help_and_docs_skip_planned_commands() -> None:
    help_text = render_help(Access.ADMIN)
    markdown = render_markdown()
    for spec in planned_specs():
        assert f"/{spec.name} " not in help_text + " ", spec.name
        assert f"`/{spec.name}`" not in markdown, spec.name
    # Синоним может встретиться в описании другой команды, поэтому смотрим колонку «Синонимы».
    documented = set()
    for line in markdown.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) == 7 and cells[0].startswith("`/"):
            documented.update(word.strip() for word in cells[1].split(","))
    for spec in planned_specs():
        assert not set(spec.ru) & documented, spec.name


async def test_help_command_uses_caller_role() -> None:
    sent: list[str] = []

    class Msg:
        chat = SimpleNamespace(id=CHAT_ID, type="supergroup")

        async def answer(self, text: str, **kwargs: object) -> None:
            sent.append(text)

    await command_handlers.cmd_help(Msg())  # type: ignore[arg-type]
    await command_handlers.cmd_help(Msg(), Access.ADMIN)  # type: ignore[arg-type]
    assert "/mode" not in sent[0]
    assert "/mode" in sent[1]


# --- Меню Telegram ---------------------------------------------------------


MENU_NAME = re.compile(r"[a-z0-9_]{1,32}")


@pytest.mark.parametrize("access", list(Access))
@pytest.mark.parametrize("scope", [None, *Scope])
def test_menu_is_latin_only(access: Access, scope: Scope | None) -> None:
    for command in menu_commands(access, scope=scope):
        assert MENU_NAME.fullmatch(command.command), command.command
        assert 3 <= len(command.description) <= 256


def test_menu_content_by_level() -> None:
    everyone = {command.command for command in menu_commands(Access.ALL)}
    assert everyone == names_for(Access.ALL)
    assert {"start", "help", "ping", "id"} <= everyone
    admin = {command.command for command in menu_commands(Access.ADMIN)}
    assert admin == implemented_names()
    group = {command.command for command in menu_commands(Access.ADMIN, scope=Scope.GROUP)}
    private = {command.command for command in menu_commands(Access.ADMIN, scope=Scope.PRIVATE)}
    assert "mode" in group
    assert "mode" not in private
    assert "mute" in group and "mute" not in private  # ручные меры — только в группе
    assert not {spec.name for spec in planned_specs()} & admin  # planned в меню не попадают


async def test_publish_bot_commands_sends_latin_menus() -> None:
    sent: list[tuple[list, object]] = []

    class FakeBot:
        async def set_my_commands(self, commands: list, scope: object = None) -> None:
            sent.append((commands, scope))

    await publish_bot_commands(FakeBot())  # type: ignore[arg-type]
    assert [type(scope).__name__ for _, scope in sent] == [
        "BotCommandScopeDefault",
        "BotCommandScopeAllChatAdministrators",
        "BotCommandScopeAllPrivateChats",
    ]
    for commands, _ in sent:
        assert commands
        assert all(MENU_NAME.fullmatch(command.command) for command in commands)
        assert not {"health", "diag"} & {command.command for command in commands}


def test_visible_commands_respect_scope() -> None:
    names = {spec.name for spec in visible_commands(Access.ADMIN, scope=Scope.PRIVATE)}
    assert "settings" not in names
    assert "check" in names


# --- docs/COMMANDS.md ------------------------------------------------------


def test_commands_doc_matches_registry() -> None:
    actual = DOC_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert actual == render_markdown(), (
        "docs/COMMANDS.md устарел: .venv/Scripts/python.exe scripts/gen_commands_doc.py"
    )


def test_commands_doc_lists_implemented_commands() -> None:
    markdown = render_markdown()
    for spec in implemented_commands():
        assert f"| `/{spec.name}` |" in markdown
        for word in spec.ru:
            assert word in markdown
    assert "| Команда | Синонимы | Аргументы | Права |" in markdown


# --- Сквозной прогон через реальную сборку приложения ----------------------


async def test_real_dispatcher_routes_commands_and_stays_silent_on_unknown(
    db: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers: list[str] = []

    async def fake_answer(self: Message, text: str, **kwargs: object) -> None:
        answers.append(text)

    monkeypatch.setattr(Message, "answer", fake_answer)

    class Recorder:
        async def execute(self, action: object) -> None:
            pass

    dispatcher = create_dispatcher(
        db, Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()), executor=Recorder()
    )
    bot = Bot(token=FAKE_TOKEN)
    bot._me = SimpleNamespace(username=BOT_USERNAME, active_usernames=None)  # type: ignore[assignment]

    async def send(text: str, user_id: int) -> None:
        update = Update(
            update_id=user_id,
            message=Message(
                message_id=user_id,
                date=datetime.now(UTC),
                chat=Chat(id=user_id, type="private"),
                from_user=User(id=user_id, is_bot=False, first_name="Тест"),
                text=text,
            ),
        )
        await dispatcher.feed_update(bot, update)

    try:
        await send(".ПИНГ", 1)
        await send("/ping@ModBot", 2)
        await send("пинг", 3)
        await send("!что-то", 4)
        # Незнакомое слово и (если есть) запланированная команда: оба молчат.
        await send("!" + (planned_specs()[0].words[-1] if planned_specs() else "несуществует"), 5)
        await send("!помощь", 6)
        await send(".вкл", 7)  # группа нужна: в личке отказ
    finally:
        await bot.session.close()

    assert answers[:2] == [ru.PONG, ru.PONG]
    shown = _slash_commands(answers[2])
    assert {"ping", "check"} <= shown  # в личке пользователь — хозяин диалога
    assert "mode" not in shown  # но групповые команды в личке не показываются
    assert answers[3:] == [ru.GROUP_ONLY]
    assert len(answers) == 4


async def test_on_off_switch_chat_mode(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    answers: list[str] = []

    class Msg:
        chat = SimpleNamespace(id=CHAT_ID, type="supergroup", title="Тестовый чат")
        from_user = SimpleNamespace(id=USER_ID)

        async def answer(self, text: str, **kwargs: object) -> None:
            answers.append(text)

    class AdminBot:
        id = 999

        async def get_chat_member(self, chat_id: int, user_id: int) -> object:
            return SimpleNamespace(status="administrator")

    bot = AdminBot()
    await command_handlers.cmd_off(Msg(), bot, repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.mode == "off"
    assert answers[-1] == ru.MODE_OFF

    await command_handlers.cmd_off(Msg(), bot, repos)  # type: ignore[arg-type]
    assert answers[-1] == ru.MODE_SAME.format(mode="выключена")

    await command_handlers.cmd_on(Msg(), bot, repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.mode == "review"
    assert answers[-1] == ru.MODE_ON


async def test_on_off_require_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    answers: list[str] = []

    class Msg:
        chat = SimpleNamespace(id=CHAT_ID, type="supergroup", title="Тестовый чат")
        from_user = SimpleNamespace(id=USER_ID)

        async def answer(self, text: str, **kwargs: object) -> None:
            answers.append(text)

    class MemberBot:
        id = 999

        async def get_chat_member(self, chat_id: int, user_id: int) -> object:
            return SimpleNamespace(status="member")

    await command_handlers.cmd_off(Msg(), MemberBot(), repos)  # type: ignore[arg-type]
    assert answers == [ru.ADMIN_ONLY]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.mode == "review"
