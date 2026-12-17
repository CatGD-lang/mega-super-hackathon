"""The hidden rename command and the public site share one persistent name."""

from html import escape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage, SetMyName
from aiogram.types import Update

from app.db.database import MIGRATIONS_DIR, init_db
from app.handlers.commands import BRANDING_OWNER_ID, build_router
from app.services.branding import DEFAULT_NAME, project_name
from app.texts import ru
from web.app import SITE_DIR, create_app

TOKEN = "123456789:" + "A" * 35
NAME = 'Новый <Проект> & "Друзья" 🛡'


async def test_branding_upgrade_replaces_legacy_name_but_preserves_custom_name(tmp_path: Path) -> None:
    prior = tmp_path / "prior"
    prior.mkdir()
    for migration in MIGRATIONS_DIR.glob("*.sql"):
        if migration.name[:3] < "033":
            (prior / migration.name).write_bytes(migration.read_bytes())

    for i, (saved, expected) in enumerate((("Щит-Контур", "Phylax Chat Manager"), (NAME, NAME))):
        async with aiosqlite.connect(tmp_path / f"branding-{i}.db") as conn:
            await init_db(conn, prior)
            await conn.execute("INSERT INTO project_branding(id, name) VALUES (1, ?)", (saved,))
            await conn.commit()
            assert await init_db(conn) == ["033_phylax_branding"]
            assert await project_name(conn) == expected


def update(text: str, *, user_id: int = BRANDING_OWNER_ID, chat_type: str = "private") -> Update:
    return Update.model_validate({
        "update_id": 1,
        "message": {
            "message_id": 1,
            "chat": {"id": user_id if chat_type == "private" else -1001, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "date": 1,
            "text": text,
        },
    })


async def test_hidden_command_changes_all_site_pages_and_telegram(
    db: aiosqlite.Connection, tmp_path: Path, monkeypatch
) -> None:
    dispatcher = Dispatcher(db=db)
    dispatcher.include_router(build_router())
    bot = Bot(token=TOKEN)
    bot._me = SimpleNamespace(username="TestBot", active_usernames=None)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(bot.session, "make_request", send)
    app = create_app(tmp_path / "test.db", backend="sqlite")

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            old_page = await client.get("/portal.html")
            assert DEFAULT_NAME in old_page.text

            for event in (
                update("/change_name Other", user_id=42),
                update("/change_name Other", chat_type="supergroup"),
                update("/change_name@SomeOtherBot Other"),
            ):
                await dispatcher.feed_update(bot, event)
            send.assert_not_awaited()
            assert await project_name(db) == DEFAULT_NAME

            for invalid in ("", "a" * 65, "two\nlines", "a\x00b"):
                await dispatcher.feed_update(bot, update(f"/change_name {invalid}"))
                assert send.await_args.args[1].text == ru.BRANDING_USAGE
            assert await project_name(db) == DEFAULT_NAME

            send.reset_mock()
            await dispatcher.feed_update(bot, update(f"/change_name@TesTBot {NAME}"))
            rename, answer = [call.args[1] for call in send.await_args_list]
            assert isinstance(rename, SetMyName) and rename.name == NAME
            assert isinstance(answer, SendMessage) and escape(NAME) in answer.text
            assert await project_name(db) == NAME

            for path in ["/", *[f"/{file.name}" for file in SITE_DIR.glob("*.html")]]:
                page = await client.get(path, headers={"If-None-Match": old_page.headers["etag"]})
                assert page.status_code == 200 and page.headers["cache-control"] == "no-cache"
                assert escape(NAME) in page.text and DEFAULT_NAME not in page.text
                assert NAME not in page.text
            assert not (await client.head("/portal.html")).content
            css = await client.get("/assets/css/app.css")
            assert (await client.get(
                "/assets/css/app.css", headers={"If-None-Match": css.headers["etag"]}
            )).status_code == 304

            await dispatcher.feed_update(bot, update("/start", user_id=42))
            assert send.await_args.args[1].text.startswith(f"<b>{escape(NAME)}")
            await dispatcher.feed_update(bot, update("/help", user_id=43))
            assert "/change_name" not in send.await_args.args[1].text

            send.return_value = False
            await dispatcher.feed_update(bot, update("/change_name Другое имя"))
            assert ru.BRANDING_TELEGRAM_PENDING in send.await_args.args[1].text
            assert "Другое имя" in (await client.get("/portal.html")).text
    finally:
        await bot.session.close()
