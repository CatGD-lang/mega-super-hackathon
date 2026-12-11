"""ЛС-флоу портала: кнопки «Создать организацию» и «Получить код».

Хендлеры вызываются напрямую с фейковым callback — без сети и Telegram.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.handlers import portal as portal_flow
from app.services import portal
from app.utils.settings import Settings

USER = 42
SETTINGS = Settings(bot_token="1:x", allowed_chat_ids=(), site_url="https://shield.example/portal")


class FakeMessage:
    def __init__(self) -> None:
        self.answers: list[tuple[str, dict]] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append((text, kwargs))


class FakeCallback:
    def __init__(self, data: str = "", user_id: int = USER) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, is_bot=False)
        self.message = FakeMessage()
        self.answers: list[tuple[str | None, bool]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


async def test_create_org_from_dm(db) -> None:
    callback = FakeCallback("portal:create")
    await portal_flow.on_create(callback, db, SETTINGS)  # type: ignore[arg-type]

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
    await portal_flow.on_create(callback, db, SETTINGS)  # type: ignore[arg-type]

    assert callback.message.answers == []
    text, show_alert = callback.answers[0]
    assert show_alert is True
    assert str(portal.MAX_ORGS_PER_OWNER) in text


async def test_code_without_orgs_asks_to_create(db) -> None:
    callback = FakeCallback("portal:code")
    await portal_flow.on_code(callback, db, SETTINGS)  # type: ignore[arg-type]

    assert callback.message.answers == []
    text, show_alert = callback.answers[0]
    assert show_alert is True
    assert "Создать организацию" in text


async def test_code_for_single_org_is_sent(db) -> None:
    org = await portal.create_org(db, USER)
    callback = FakeCallback("portal:code")
    await portal_flow.on_code(callback, db, SETTINGS)  # type: ignore[arg-type]

    text, _ = callback.message.answers[0]
    assert "Код подключения" in text
    assert org["name"] in text

    row = await (
        await db.execute("SELECT org_id, kind, role_key, telegram_id FROM portal_codes")
    ).fetchone()
    assert row["org_id"] == org["id"]
    assert row["kind"] == "connect"
    assert row["role_key"] == "owner"
    assert row["telegram_id"] == USER


async def test_code_with_many_orgs_shows_chooser(db) -> None:
    first = await portal.create_org(db, USER)
    second = await portal.create_org(db, USER)
    callback = FakeCallback("portal:code")
    await portal_flow.on_code(callback, db, SETTINGS)  # type: ignore[arg-type]

    text, kwargs = callback.message.answers[0]
    assert "Выберите организацию" in text
    markup = kwargs["reply_markup"]
    callbacks = [row[0].callback_data for row in markup.inline_keyboard]
    assert callbacks == [
        f"portal:code:{first['id']}",
        f"portal:code:{second['id']}",
    ]

    chosen = FakeCallback(f"portal:code:{second['id']}")
    await portal_flow.on_code_org(chosen, db, SETTINGS)  # type: ignore[arg-type]
    code_text, _ = chosen.message.answers[0]
    assert second["name"] in code_text


async def test_code_rejects_foreign_org(db) -> None:
    foreign = await portal.create_org(db, USER + 1)
    callback = FakeCallback(f"portal:code:{foreign['id']}")
    await portal_flow.on_code_org(callback, db, SETTINGS)  # type: ignore[arg-type]

    assert callback.message.answers == []
    text, show_alert = callback.answers[0]
    assert show_alert is True
    assert "владелец" in text


@pytest.mark.parametrize("data", ["portal:code", "portal:code:x", "portal:code:1:2"])
async def test_code_org_ignores_bad_payload(db, data: str) -> None:
    callback = FakeCallback(data)
    await portal_flow.on_code_org(callback, db, SETTINGS)  # type: ignore[arg-type]
    assert callback.message.answers == []
