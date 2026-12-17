"""ЛС-флоу портала: кнопки «Создать организацию» и «Получить код».

Хендлеры вызываются напрямую с фейковым callback — без сети и Telegram.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Update

from app.bot import create_dispatcher
from app.db.contract.protocol import PortalStore
from app.db.sqlite_store import SqlitePortalStore
from app.handlers import portal as portal_flow
from app.services import portal
from app.utils.settings import Settings

USER = 42
SETTINGS = Settings(bot_token="1:x", allowed_chat_ids=(), site_url="https://shield.example/portal")


class FakeMessage:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(type="private", id=USER)
        self.answers: list[tuple[str, dict]] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append((text, kwargs))


class FakeCallback:
    def __init__(self, data: str = "", user_id: int = USER) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, is_bot=False)
        self.message = FakeMessage()
        self.message.chat.id = user_id
        self.answers: list[tuple[str | None, bool]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


async def test_create_org_from_dm(db) -> None:
    callback = FakeCallback("portal:create")
    await portal_flow.on_create(callback, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]

    assert callback.answers == [(None, False)]
    text, _ = callback.message.answers[0]
    assert "Организация создана" in text
    assert SETTINGS.site_url in text
    assert "1" in text
    orgs = await portal.list_orgs(db, USER)
    assert len(orgs) == 1
    assert orgs[0]["name"] == "Организация 1"


async def test_create_org_reports_limit(db) -> None:
    for _ in range(portal.MAX_ORGS_PER_OWNER):
        await portal.create_org(db, USER)

    callback = FakeCallback("portal:create")
    await portal_flow.on_create(callback, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]

    assert callback.message.answers == []
    text, show_alert = callback.answers[0]
    assert show_alert is True
    assert str(portal.MAX_ORGS_PER_OWNER) in text


async def test_code_without_orgs_asks_to_create(db) -> None:
    callback = FakeCallback("portal:code")
    await portal_flow.on_code(callback, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]

    assert callback.message.answers == []
    text, show_alert = callback.answers[0]
    assert show_alert is True
    assert "Создать организацию" in text


async def test_code_for_single_org_is_sent(db) -> None:
    org = await portal.create_org(db, USER)
    callback = FakeCallback("portal:code")
    await portal_flow.on_code(callback, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]

    text, _ = callback.message.answers[0]
    assert "Код подключения" in text
    assert org["name"] in text

    row = await (
        await db.execute("SELECT org_id, kind, role_key, telegram_id, code FROM portal_codes")
    ).fetchone()
    assert row["org_id"] == org["id"]
    assert row["kind"] == "connect"
    assert row["role_key"] == "owner"
    assert row["telegram_id"] == USER
    with pytest.raises(portal.PortalError) as error:
        await portal.redeem_code(db, row["code"], USER + 1)
    assert error.value.code == "code_invalid"
    assert (await portal.redeem_code(db, row["code"], USER))["org"]["id"] == org["id"]


async def test_code_with_many_orgs_shows_chooser(db) -> None:
    first = await portal.create_org(db, USER)
    second = await portal.create_org(db, USER)
    callback = FakeCallback("portal:code")
    await portal_flow.on_code(callback, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]

    text, kwargs = callback.message.answers[0]
    assert "Для какой организации нужен код?" in text
    markup = kwargs["reply_markup"]
    callbacks = [row[0].callback_data for row in markup.inline_keyboard]
    assert callbacks == [
        f"portal:code:{first['id']}",
        f"portal:code:{second['id']}",
    ]

    chosen = FakeCallback(f"portal:code:{second['id']}")
    await portal_flow.on_code_org(chosen, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]
    code_text, _ = chosen.message.answers[0]
    assert second["name"] in code_text


async def test_code_rejects_foreign_org(db) -> None:
    foreign = await portal.create_org(db, USER + 1)
    callback = FakeCallback(f"portal:code:{foreign['id']}")
    await portal_flow.on_code_org(callback, SqlitePortalStore(db), SETTINGS)  # type: ignore[arg-type]

    assert callback.message.answers == []
    text, show_alert = callback.answers[0]
    assert show_alert is True
    assert "владелец" in text


@pytest.mark.parametrize(
    "data",
    [
        "portal:code",
        "portal:code:x",
        "portal:code:1:2",
        "portal:code:²",
        "portal:code:0",
        "portal:code:9223372036854775808",
        "other:code:1",
    ],
)
async def test_code_org_ignores_bad_payload(data: str) -> None:
    callback = FakeCallback(data)
    store = Mock(spec=PortalStore)
    await portal_flow.on_code_org(callback, store, SETTINGS)  # type: ignore[arg-type]
    assert callback.message.answers == []
    assert callback.answers == [(None, False)]
    assert not store.mock_calls


@pytest.mark.parametrize(
    "handler", [portal_flow.on_create, portal_flow.on_code, portal_flow.on_code_org]
)
@pytest.mark.parametrize("chat_type, chat_id", [("supergroup", -100), ("private", USER + 1)])
async def test_callbacks_do_not_touch_store_outside_own_dm(handler, chat_type, chat_id) -> None:
    callback = FakeCallback("portal:code:1")
    callback.message.chat = SimpleNamespace(type=chat_type, id=chat_id)
    store = Mock(spec=PortalStore)

    await handler(callback, store, SETTINGS)

    assert callback.answers == [(None, False)]
    assert callback.message.answers == []
    assert not store.mock_calls


def _update(data: str) -> Update:
    user = {"id": USER, "is_bot": False, "first_name": "Test"}
    return Update.model_validate(
        {
            "update_id": 1,
            "callback_query": {
                "id": "test-callback",
                "from": user,
                "chat_instance": "test-chat",
                "data": data,
                "message": {
                    "message_id": 1,
                    "chat": {"id": USER, "type": "private"},
                    "date": 1,
                },
            },
        }
    )


async def test_dispatcher_uses_portal_store_without_sqlite(monkeypatch) -> None:
    def unexpected_sqlite(_conn):
        pytest.fail("Store-рантайм не должен создавать SQLite-адаптер")

    monkeypatch.setattr(portal_flow, "SqlitePortalStore", unexpected_sqlite)
    store = Mock(spec=PortalStore)
    org = {"id": 71, "name": "<Организация>", "is_owner": True}
    store.create_org.return_value = org
    store.list_orgs.return_value = [{"id": 70, "is_owner": False}, org]
    store.create_connect_code.return_value = {"code": "TEST-CODE"}
    store.get_org.return_value = org
    dispatcher = Dispatcher(portal_store=store, app_settings=SETTINGS)
    dispatcher.include_router(portal_flow.build_router())
    session = AsyncMock()
    bot = Bot(token="1:x", session=session)

    await dispatcher.feed_update(bot, _update("portal:create"))
    await dispatcher.feed_update(bot, _update("portal:code"))

    store.create_org.assert_awaited_once_with(USER)
    store.list_orgs.assert_awaited_once_with(USER)
    store.create_connect_code.assert_awaited_once_with(71, USER)
    store.get_org.assert_awaited_once_with(71)
    methods = [call.args[1] for call in session.await_args_list]
    assert [type(method) for method in methods] == [
        AnswerCallbackQuery,
        SendMessage,
        AnswerCallbackQuery,
        SendMessage,
    ]
    assert "&lt;Организация&gt;" in methods[1].text
    assert "TEST-CODE" in methods[3].text
    assert methods[3].chat_id == USER


async def test_dispatcher_adapts_existing_sqlite_connection(db) -> None:
    dispatcher = create_dispatcher(db, SETTINGS)
    bot = Bot(token="1:x", session=AsyncMock())

    await dispatcher.feed_update(bot, _update("portal:create"))
    await dispatcher.feed_update(bot, _update("portal:code"))

    (org,) = await portal.list_orgs(db, USER)
    async with db.execute("SELECT org_id, telegram_id FROM portal_codes") as cursor:
        code = await cursor.fetchone()
    assert tuple(code) == (org["id"], USER)
