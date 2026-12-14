"""Интеграционный baseline: апдейт бота и чтение сайта из одного SQLite-файла.

Проверяем сквозную связку, которой нет ни в ``test_dispatch.py`` (там только
репозитории бота), ни в ``test_web_api.py`` (там события засеваются напрямую):

1. настоящий aiogram ``Dispatcher`` с синтетическим ``Update`` прогоняет
   сообщение через боевой конвейер (фильтр -> middleware -> хендлер ->
   сервис -> исполнитель);
2. ``Bot`` создан с фейковым токеном, а действия складывает тестовый
   исполнитель — реальный Telegram не вызывается;
3. событие не подкладывается в БД руками: его пишет сам бот в созданный
   ``tmp_path`` файл SQLite;
4. отдельное ASGI-приложение сайта (``web.app.create_app``) читает этот же
   файл с диска через настоящие ``/api/events`` и ``/api/dashboard``.

Регрессия ловит рассинхрон «бот пишет в файл, а сайт не видит событие»
(разные пути/схемы/незакоммиченные транзакции). PostgreSQL и пользовательская
БД не используются: окружение чистится от ``SHIELD_*`` и ``DATABASE_PATH``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

pytest.importorskip("fastapi", reason="зависимости веб-дашборда: web/requirements.txt")
httpx = pytest.importorskip("httpx", reason="ASGITransport требует httpx: web/requirements.txt")

from aiogram import Bot  # noqa: E402
from aiogram.types import Chat, Message, Update, User  # noqa: E402

from app.bot import create_dispatcher  # noqa: E402
from app.db.database import connect, init_db  # noqa: E402
from app.db.repositories import Repositories  # noqa: E402
from app.services import portal  # noqa: E402
from app.services.actions import ActionKind, ModerationAction  # noqa: E402
from app.utils.settings import Settings  # noqa: E402
from web.app import create_app  # noqa: E402
from web.security import SESSION_COOKIE  # noqa: E402

CHAT_ID = -1007777777777
USER_ID = 4242
FAKE_TOKEN = "123456789:" + "A" * 35
REVIEW_TEXT = "Быстрые деньги без вложений, дешёвые подписчики t.me/spam_channel"


class RecordingExecutor:
    """Фейковый исполнитель: запоминает действия вместо вызовов Telegram."""

    def __init__(self) -> None:
        self.actions: list[ModerationAction] = []

    async def execute(self, action: ModerationAction) -> None:
        self.actions.append(action)


def _make_update(text: str, message_id: int = 10) -> Update:
    """Синтетический ``Update`` обычного сообщения в супергруппе."""
    return Update(
        update_id=message_id,
        message=Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=CHAT_ID, type="supergroup", title="Тестовый чат"),
            from_user=User(
                id=USER_ID,
                is_bot=False,
                first_name="Тест",
                username="tester",
            ),
            text=text,
        ),
    )


@pytest.fixture
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Убрать переменные окружения, которые переключают сайт на PG/другую БД."""
    for name in (
        "SHIELD_STORE",
        "SHIELD_PG_DSN",
        "SHIELD_PG_POOL",
        "SHIELD_CSRF",
        "SHIELD_COOKIE_SECURE",
        "SHIELD_ALLOWED_ORIGINS",
        "DATABASE_PATH",
    ):
        monkeypatch.delenv(name, raising=False)


async def test_bot_event_is_visible_to_site_api(tmp_path, isolated_env) -> None:
    """Событие, записанное ботом в файл, отдают настоящие эндпоинты сайта."""
    db_path = tmp_path / "sync-baseline.db"
    conn = await connect(db_path)
    try:
        await init_db(conn)
        repos = Repositories.from_connection(conn)
        # Засеваем только чат: само проверяемое событие создаёт конвейер бота.
        await repos.chats.get_or_create(CHAT_ID, title="Тестовый чат")

        recorder = RecordingExecutor()
        dispatcher = create_dispatcher(
            conn,
            Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()),
            executor=recorder,
        )
        bot = Bot(token=FAKE_TOKEN)
        try:
            await dispatcher.feed_update(bot, _make_update(REVIEW_TEXT))
        finally:
            await bot.session.close()

        assert [action.kind for action in recorder.actions] == [ActionKind.NOTIFY_ADMINS]

        bot_events = await repos.events.recent(chat_id=CHAT_ID)
        assert len(bot_events) == 1
        bot_event = bot_events[0]
        assert bot_event.verdict == "review"

        # Отдельное приложение сайта читает тот же файл через настоящий ASGI.
        org = await portal.create_org(conn, USER_ID)
        await portal.link_chat(conn, CHAT_ID, USER_ID)
        token = await portal.create_session(conn, USER_ID, active_org_id=org["id"])
        app = create_app(db_path)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            client.cookies.set(SESSION_COOKIE, token)
            events = (await client.get("/api/events")).json()
            assert events["total"] == 1
            item = events["items"][0]
            # Та же строка, что записал бот: сверяем id и правило, а не константы.
            assert item["id"] == bot_event.id
            assert item["chat_id"] == CHAT_ID
            assert item["verdict"] == "review"
            assert item["rule_id"] == bot_event.rule_id
            assert item["rule_id"]

            dashboard = (await client.get("/api/dashboard")).json()

        assert dashboard["kpis"]["events_total"] == 1
        assert dashboard["kpis"]["chats_enabled"] == 1
        assert dashboard["verdicts"]["review"] == 1
    finally:
        await conn.close()


async def test_bot_group_message_is_visible_to_owner_in_message_feed(tmp_path, isolated_env):
    path = tmp_path / "feed-baseline.db"
    conn = await connect(path)
    try:
        await init_db(conn)
        org = await portal.create_org(conn, USER_ID)
        await Repositories.from_connection(conn).chats.get_or_create(CHAT_ID, title="Тестовый чат")
        await portal.link_chat(conn, CHAT_ID, USER_ID)
        token = await portal.create_session(conn, USER_ID, active_org_id=org["id"])
        recorder = RecordingExecutor()
        dispatcher = create_dispatcher(
            conn, Settings(bot_token=FAKE_TOKEN, allowed_chat_ids=()), executor=recorder
        )
        bot = Bot(token=FAKE_TOKEN)
        try:
            update = _make_update("Обычное сообщение")
            await dispatcher.feed_update(bot, update)
            await dispatcher.feed_update(bot, update)
            await dispatcher.feed_update(bot, _make_update(REVIEW_TEXT, message_id=11))
        finally:
            await bot.session.close()

        transport = httpx.ASGITransport(app=create_app(path, backend="sqlite", serve_site=False))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            client.cookies.set(SESSION_COOKIE, token)
            base = "/api/message-feed/chats"
            assert (await client.get(base)).raise_for_status().json()["items"] == [
                {"chat_id": str(CHAT_ID), "title": "Тестовый чат"}
            ]
            rows = (await client.get(f"{base}/{CHAT_ID}/messages")).raise_for_status().json()
            flagged, row = rows["items"]
            assert flagged["text"] == REVIEW_TEXT
            assert [action.kind for action in recorder.actions] == [ActionKind.NOTIFY_ADMINS]
            assert row["text"] == "Обычное сообщение"
            assert row["username"] == "tester"
            assert row["user_id"] == str(USER_ID)
            assert row["message_url"] == "https://t.me/c/7777777777/10"
    finally:
        await conn.close()
