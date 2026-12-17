"""Админ-команды: режим, проверка текста и статистика."""

from __future__ import annotations

from types import SimpleNamespace

import aiosqlite
from aiogram.filters import CommandObject

from app.analysis.base import ActionHint, Category, Finding, Severity, aggregate
from app.db.repositories import Repositories
from app.handlers.commands import (
    cmd_banduration,
    cmd_check,
    cmd_editpolicy,
    cmd_lastlog,
    cmd_mode,
    cmd_muteduration,
    cmd_settings,
    cmd_stats,
    cmd_threshold,
    cmd_wl,
)
from app.texts import ru

CHAT_ID = -1001
USER_ID = 42


class FakeMessage:
    def __init__(self, chat_type: str = "supergroup", *, reply_user_id: int | None = None) -> None:
        self.chat = SimpleNamespace(id=CHAT_ID, type=chat_type, title="Тестовый чат")
        self.from_user = SimpleNamespace(id=USER_ID)
        self.reply_to_message = (
            SimpleNamespace(from_user=SimpleNamespace(id=reply_user_id))
            if reply_user_id is not None
            else None
        )
        self.answers: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append(text)


class FakeBot:
    def __init__(
        self,
        status: str = "administrator",
        *,
        bot_status: str | None = None,
        can_delete: bool = True,
        can_restrict: bool = True,
    ) -> None:
        self.id = 999
        # status — роль автора команды, bot_status — роль самого бота.
        self.status = status
        self.bot_status = bot_status or status
        self.can_delete = can_delete
        self.can_restrict = can_restrict

    async def get_chat_member(self, chat_id: int, user_id: int) -> object:
        if user_id == self.id:
            return SimpleNamespace(
                status=self.bot_status,
                can_delete_messages=self.can_delete,
                can_restrict_members=self.can_restrict,
            )
        return SimpleNamespace(status=self.status)


class FakeModeration:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def preview(self, text: str, *, chat: object) -> object:
        self.calls.append(text)
        finding = Finding(
            rule_id="test_rule",
            title="Тестовое правило",
            category=Category.SPAM,
            severity=Severity.HIGH,
            score=80,
            action_hint=ActionHint.BLOCK,
            detector="test",
        )
        return aggregate(
            (finding,),
            review_threshold=getattr(chat, "review_threshold", 30),
            block_threshold=getattr(chat, "block_threshold", 70),
        )


async def test_mode_requires_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_mode(  # type: ignore[arg-type]
        message,
        CommandObject(args="auto"),
        FakeBot(status="member"),
        repos,
    )

    assert message.answers == [ru.ADMIN_ONLY]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.mode == "review"


async def test_mode_switches_and_shows_current(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()
    bot = FakeBot()

    await cmd_mode(message, CommandObject(args="auto"), bot, repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.mode == "auto"
    assert "Сейчас: автоматическая" in message.answers[-1]

    await cmd_mode(message, CommandObject(args=None), bot, repos)  # type: ignore[arg-type]
    assert "Отправлять на проверку: от 30 баллов" in message.answers[-1]


async def test_mode_rejects_unknown_value(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_mode(  # type: ignore[arg-type]
        message,
        CommandObject(args="maybe"),
        FakeBot(),
        repos,
    )

    assert "maybe" in message.answers[-1]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert chat.mode == "review"


async def test_mode_is_group_only(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    message = FakeMessage(chat_type="private")

    await cmd_mode(  # type: ignore[arg-type]
        message,
        CommandObject(args="auto"),
        FakeBot(),
        repos,
    )

    assert message.answers == [ru.GROUP_ONLY]


async def test_check_shows_verdict_without_actions(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()
    moderation = FakeModeration()

    await cmd_check(  # type: ignore[arg-type]
        message,
        CommandObject(args="спам и ссылка"),
        FakeBot(),
        repos,
        moderation,
    )

    assert moderation.calls == ["спам и ссылка"]
    assert "Решение: <b>блокировка</b>" in message.answers[-1]
    assert "Тестовое правило" in message.answers[-1] and "test_rule" not in message.answers[-1]
    assert await repos.events.recent(chat_id=CHAT_ID) == []


async def test_check_requires_text(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_check(  # type: ignore[arg-type]
        message,
        CommandObject(args=None),
        FakeBot(),
        repos,
        FakeModeration(),
    )

    assert message.answers == [ru.CHECK_USAGE]


async def test_stats_counts_events_and_warnings(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.events.add(CHAT_ID, verdict="review", score=40, rule_id="spam_rule")
    await repos.events.add(CHAT_ID, verdict="block", score=80, rule_id="chat_stopword")
    await repos.warnings.add(CHAT_ID, USER_ID, rule_id="spam_rule", ttl_seconds=3600)
    message = FakeMessage()

    await cmd_stats(message, FakeBot(), db, repos)  # type: ignore[arg-type]

    text = message.answers[-1]
    assert "Всего записей: <b>2</b>" in text
    assert "На проверку: 1" in text
    assert "Заблокировано: 1" in text
    assert "Действующих предупреждений: 1" in text
    assert "стоп-слово чата — 1" in text


async def test_stats_requires_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_stats(message, FakeBot(status="member"), db, repos)  # type: ignore[arg-type]

    assert message.answers == [ru.ADMIN_ONLY]


async def test_wl_add_by_id(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_wl(  # type: ignore[arg-type]
        message,
        CommandObject(args="add 777"),
        FakeBot(),
        repos,
    )

    assert await repos.whitelist.is_whitelisted(CHAT_ID, 777)
    assert "777" in message.answers[-1]


async def test_wl_add_by_reply(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage(reply_user_id=555)

    await cmd_wl(  # type: ignore[arg-type]
        message,
        CommandObject(args="add"),
        FakeBot(),
        repos,
    )

    assert await repos.whitelist.is_whitelisted(CHAT_ID, 555)


async def test_wl_add_twice_reports_existing(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.whitelist.add(CHAT_ID, 777)
    message = FakeMessage()

    await cmd_wl(message, CommandObject(args="add 777"), FakeBot(), repos)  # type: ignore[arg-type]

    assert message.answers == [ru.WL_EXISTS.format(user_id=777)]


async def test_wl_add_and_remove_by_username_in_current_chat(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    other_chat_id = CHAT_ID - 1
    await repos.chats.get_or_create(CHAT_ID)
    await repos.chats.get_or_create(other_chat_id)
    await repos.seen_users.touch(CHAT_ID, 777, username="SomeUser", now=100)
    await repos.seen_users.touch(other_chat_id, 888, username="SomeUser", now=200)
    await repos.whitelist.add(other_chat_id, 888)
    message = FakeMessage()
    bot = FakeBot()

    await cmd_wl(message, CommandObject(args="add @someuser"), bot, repos)  # type: ignore[arg-type]
    assert message.answers == [ru.WL_ADDED.format(user_id=777)]
    assert await repos.whitelist.is_whitelisted(CHAT_ID, 777)
    assert not await repos.whitelist.is_whitelisted(CHAT_ID, 888)

    await cmd_wl(message, CommandObject(args="remove @SOMEUSER"), bot, repos)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.WL_REMOVED.format(user_id=777)
    assert not await repos.whitelist.is_whitelisted(CHAT_ID, 777)
    assert await repos.whitelist.is_whitelisted(other_chat_id, 888)


async def test_wl_username_not_found_in_current_chat(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    other_chat_id = CHAT_ID - 1
    await repos.chats.get_or_create(other_chat_id)
    await repos.seen_users.touch(other_chat_id, 888, username="OtherUser")
    message = FakeMessage()

    await cmd_wl(message, CommandObject(args="add @OtherUser"), FakeBot(), repos)  # type: ignore[arg-type]
    assert message.answers == [ru.MANUAL_UNKNOWN_USERNAME.format(username="@OtherUser")]
    assert not await repos.whitelist.list(CHAT_ID)


async def test_wl_remove(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.whitelist.add(CHAT_ID, 777)
    message = FakeMessage()

    await cmd_wl(  # type: ignore[arg-type]
        message,
        CommandObject(args="remove 777"),
        FakeBot(),
        repos,
    )

    assert not await repos.whitelist.is_whitelisted(CHAT_ID, 777)
    assert message.answers == [ru.WL_REMOVED.format(user_id=777)]


async def test_wl_list_shows_entries(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.whitelist.add(CHAT_ID, 777)
    await repos.whitelist.add(CHAT_ID, 888)
    message = FakeMessage()

    await cmd_wl(message, CommandObject(args=None), FakeBot(), repos)  # type: ignore[arg-type]

    users = "\n".join(ru.WL_ENTRY.format(user_id=user_id) for user_id in (777, 888))
    assert message.answers == [ru.WL_LIST.format(count=2, users=users)]


async def test_wl_list_splits_long_output_without_losing_entries(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    user_ids = range(10**18, 10**18 + 200)
    for user_id in reversed(user_ids):
        await repos.whitelist.add(CHAT_ID, user_id)
    message = FakeMessage()

    await cmd_wl(message, CommandObject(args="list"), FakeBot(), repos)  # type: ignore[arg-type]

    header = ru.WL_LIST.format(count=len(user_ids), users="")
    assert len(message.answers) > 1
    assert all(text.startswith(header) and len(text) <= 4096 for text in message.answers)
    assert "\n".join(text.removeprefix(header) for text in message.answers) == "\n".join(
        ru.WL_ENTRY.format(user_id=user_id) for user_id in user_ids
    )


async def test_wl_list_empty(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_wl(message, CommandObject(args="list"), FakeBot(), repos)  # type: ignore[arg-type]

    assert message.answers == [ru.WL_EMPTY]


async def test_wl_bad_target(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_wl(  # type: ignore[arg-type]
        message,
        CommandObject(args="add someone"),
        FakeBot(),
        repos,
    )

    assert message.answers == [ru.WL_BAD_TARGET]


async def test_wl_requires_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_wl(  # type: ignore[arg-type]
        message,
        CommandObject(args="add 777"),
        FakeBot(status="member"),
        repos,
    )

    assert message.answers == [ru.ADMIN_ONLY]
    assert not await repos.whitelist.is_whitelisted(CHAT_ID, 777)


async def test_settings_shows_chat_configuration(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.chats.update(
        CHAT_ID,
        mode="auto",
        max_warnings=5,
        log_channel_id=-1009,
    )
    await repos.whitelist.add(CHAT_ID, 777)
    message = FakeMessage()

    await cmd_settings(message, FakeBot(), repos)  # type: ignore[arg-type]

    text = message.answers[-1]
    assert "Модерация: автоматическая" in text
    assert "Предупреждений до наказания: 5" in text
    assert "<code>-1009</code>" in text
    assert "Участников в белом списке: 1" in text
    assert "1 ч" in text


async def test_settings_is_group_only(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    message = FakeMessage(chat_type="private")

    await cmd_settings(message, FakeBot(), repos)  # type: ignore[arg-type]

    assert message.answers == [ru.GROUP_ONLY]


async def test_threshold_updates_chat(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_threshold(message, CommandObject(args="20 60"), FakeBot(), repos)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.review_threshold, chat.block_threshold) == (20, 60)
    assert "20" in message.answers[-1] and "60" in message.answers[-1]


async def test_threshold_rejects_invalid_range(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_threshold(message, CommandObject(args="80 20"), FakeBot(), repos)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.review_threshold, chat.block_threshold) == (30, 70)
    assert message.answers == [ru.THRESHOLD_INVALID]


async def test_threshold_shows_current_and_rejects_garbage(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_threshold(message, CommandObject(args=None), FakeBot(), repos)  # type: ignore[arg-type]
    assert "Отправлять на проверку: от 30 баллов" in message.answers[-1]

    await cmd_threshold(message, CommandObject(args="высоко 70"), FakeBot(), repos)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.THRESHOLD_USAGE


async def test_muteduration_sets_and_shows_default(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_muteduration(message, CommandObject(args=None), FakeBot(), repos)  # type: ignore[arg-type]
    assert "1 ч" in message.answers[-1]

    await cmd_muteduration(message, CommandObject(args="2h"), FakeBot(), repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.mute_duration == 7200
    assert "2 ч" in message.answers[-1]

    await cmd_muteduration(message, CommandObject(args="off"), FakeBot(), repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.mute_duration == 0
    assert "навсегда" in message.answers[-1]


async def test_muteduration_rejects_garbage(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_muteduration(message, CommandObject(args="30"), FakeBot(), repos)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.mute_duration == 3600
    assert message.answers == [ru.DURATION_USAGE]


async def test_banduration_sets_default(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_banduration(message, CommandObject(args="1d"), FakeBot(), repos)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.ban_duration == 86400
    assert "1 д" in message.answers[-1]


async def test_editpolicy_sets_and_shows_policy(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_editpolicy(message, CommandObject(args=None), FakeBot(), repos)  # type: ignore[arg-type]
    assert "<code>reanalyze</code>" in message.answers[-1]

    await cmd_editpolicy(message, CommandObject(args="Удалять"), FakeBot(), repos)  # type: ignore[arg-type]
    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.edit_policy == "delete"
    assert "Теперь: удалять." in message.answers[-1]


async def test_editpolicy_rejects_unknown_value(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_editpolicy(message, CommandObject(args="<b>хаос</b>"), FakeBot(), repos)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None and chat.edit_policy == "reanalyze"
    assert "<b>хаос</b>" not in message.answers[-1]
    assert "&lt;b&gt;" in message.answers[-1]


async def test_duration_commands_require_admin(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_muteduration(message, CommandObject(args="2h"), FakeBot(status="member"), repos)  # type: ignore[arg-type]
    await cmd_banduration(message, CommandObject(args="2h"), FakeBot(status="member"), repos)  # type: ignore[arg-type]
    await cmd_editpolicy(message, CommandObject(args="delete"), FakeBot(status="member"), repos)  # type: ignore[arg-type]

    chat = await repos.chats.get(CHAT_ID)
    assert chat is not None
    assert (chat.mute_duration, chat.ban_duration, chat.edit_policy) == (3600, 0, "reanalyze")


async def test_lastlog_lists_recent_events(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    await repos.events.add(
        CHAT_ID,
        verdict="block",
        score=80,
        rule_id="chat_stopword",
        action="delete+ban",
        message_id=10,
    )
    message = FakeMessage()

    await cmd_lastlog(message, CommandObject(args="5"), FakeBot(), repos)  # type: ignore[arg-type]

    text = message.answers[-1]
    assert "Причина: стоп-слово чата" in text
    assert "блокировка (80 из 100)" in text
    assert "Действие: удалить сообщение, заблокировать участника" in text
    assert "chat_stopword" not in text and "delete+ban" not in text


async def test_lastlog_empty_and_usage(db: aiosqlite.Connection) -> None:
    repos = Repositories.from_connection(db)
    await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")
    message = FakeMessage()

    await cmd_lastlog(message, CommandObject(args=None), FakeBot(), repos)  # type: ignore[arg-type]
    assert message.answers == [ru.LASTLOG_EMPTY]

    await cmd_lastlog(message, CommandObject(args="abc"), FakeBot(), repos)  # type: ignore[arg-type]
    assert message.answers[-1] == ru.LASTLOG_USAGE

    await cmd_lastlog(message, CommandObject(args="²"), FakeBot(), repos)  # type: ignore[arg-type]
    assert message.answers == [ru.LASTLOG_EMPTY, ru.LASTLOG_USAGE, ru.LASTLOG_USAGE]
