"""Личные сообщения бота: организации и коды подключения к панели.

В группе бот занимается модерацией, а в ЛС — порталом Phylax Chat Manager:
по ``/start`` показывает Telegram ID (идентичность на сайте) и кнопки.
Кнопки — inline-callback с префиксом ``portal:``:

* ``portal:create`` — создать организацию (до 10 на владельца);
* ``portal:code`` — код подключения: сразу, если организация одна,
  или через выбор ``portal:code:<org_id>``.
* ``portal:link-identity`` — код подтверждения Telegram для существующего кабинета SQLite.

Код одноразовый, живёт 5 минут, генерируется только владельцу организации.
Погашается на сайте при регистрации или после входа.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.db.contract.protocol import PortalStore
from app.db.sqlite_store import SqlitePortalStore
from app.services import portal, portal_identity
from app.texts import ru
from app.utils.settings import Settings

CALLBACK_PREFIX = "portal"
MAX_ORG_ID = 2**63 - 1


def build_router() -> Router:
    router = Router(name="portal")
    router.callback_query.middleware(_inject_portal_store)
    router.callback_query.register(on_create, F.data == f"{CALLBACK_PREFIX}:create")
    router.callback_query.register(on_code, F.data == f"{CALLBACK_PREFIX}:code")
    router.callback_query.register(on_code_org, F.data.startswith(f"{CALLBACK_PREFIX}:code:"))
    router.callback_query.register(on_link_identity, F.data == portal_identity.CALLBACK)
    return router


async def _inject_portal_store(
    handler: Callable[[CallbackQuery, dict[str, Any]], Awaitable[Any]],
    callback: CallbackQuery,
    data: dict[str, Any],
) -> Any:
    # Store-рантайм передаёт bundle.portal в контексте Dispatcher. Только старый
    # SQLite-рантайм передаёт db; адаптер не открывает нового соединения.
    if data.get("portal_store") is None and (conn := data.get("db")) is not None:
        data["portal_store"] = SqlitePortalStore(conn)
    return await handler(callback, data)


def _private_message(callback: CallbackQuery) -> Message | None:
    message = callback.message
    if (
        callback.from_user is not None
        and message is not None
        and not isinstance(message, InaccessibleMessage)
        and message.chat.type == ChatType.PRIVATE
        and message.chat.id == callback.from_user.id
    ):
        return message
    return None


def start_keyboard() -> InlineKeyboardMarkup:
    """Кнопки под приветствием в ЛС."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=ru.PORTAL_BTN_CREATE,
                    callback_data=f"{CALLBACK_PREFIX}:create",
                )
            ],
            [
                InlineKeyboardButton(
                    text=ru.PORTAL_BTN_CODE,
                    callback_data=f"{CALLBACK_PREFIX}:code",
                )
            ],
            [InlineKeyboardButton(text=portal_identity.BUTTON_TEXT,
                                  callback_data=portal_identity.CALLBACK)],
        ]
    )


async def on_link_identity(
    callback: CallbackQuery, app_settings: Settings, db: Any = None,
) -> None:
    message = _private_message(callback)
    if message is None:
        await callback.answer()
        return
    if db is None:
        await callback.answer("Привязка доступна только в кабинете SQLite.", show_alert=True)
        return
    code = await portal_identity.issue_telegram(app_settings.database_path, callback.from_user.id)
    if code is None:
        await callback.answer("Подождите несколько секунд и попробуйте снова.", show_alert=True)
        return
    await callback.answer()
    try:
        await message.answer(portal_identity.dm_text(code, callback.from_user.id))
    except TelegramAPIError:
        # There is no known-safe retry for a private message with an ambiguous outcome.
        pass


async def on_create(
    callback: CallbackQuery, portal_store: PortalStore, app_settings: Settings
) -> None:
    message = _private_message(callback)
    if message is None:
        await callback.answer()
        return
    try:
        org = await portal_store.create_org(callback.from_user.id)
    except portal.PortalError as exc:
        if exc.code == "org_limit":
            await callback.answer(
                ru.PORTAL_ORG_LIMIT.format(limit=portal.MAX_ORGS_PER_OWNER),
                show_alert=True,
            )
        else:
            await callback.answer(
                ru.PORTAL_CALLBACK_FAILED.format(
                    reason=ru.PORTAL_ERRORS.get(exc.code, ru.PORTAL_TRY_AGAIN)
                ),
                show_alert=True,
            )
        return
    await callback.answer()
    try:
        await message.answer(
            ru.PORTAL_ORG_CREATED.format(
                name=escape(org["name"]), org_id=org["id"], site_url=escape(app_settings.site_url)
            )
        )
    except TelegramAPIError:
        pass


async def on_code(
    callback: CallbackQuery, portal_store: PortalStore, app_settings: Settings
) -> None:
    message = _private_message(callback)
    if message is None:
        await callback.answer()
        return
    orgs = [org for org in await portal_store.list_orgs(callback.from_user.id) if org["is_owner"]]
    if not orgs:
        await callback.answer(ru.PORTAL_NO_ORGS, show_alert=True)
        return
    if len(orgs) == 1:
        await _send_code(callback, message, portal_store, int(orgs[0]["id"]), app_settings)
        return
    await callback.answer()
    buttons = [
        [
            InlineKeyboardButton(
                text=org["name"],
                callback_data=f"{CALLBACK_PREFIX}:code:{org['id']}",
            )
        ]
        for org in orgs
    ]
    try:
        await message.answer(
            ru.PORTAL_CODE_CHOOSE,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    except TelegramAPIError:
        pass


async def on_code_org(
    callback: CallbackQuery, portal_store: PortalStore, app_settings: Settings
) -> None:
    message = _private_message(callback)
    prefix = f"{CALLBACK_PREFIX}:code:"
    data = callback.data or ""
    raw_id = data.removeprefix(prefix)
    if (
        message is None
        or raw_id == data
        or len(raw_id) > 19
        or not raw_id.isascii()
        or not raw_id.isdecimal()
        or not 0 < (org_id := int(raw_id)) <= MAX_ORG_ID
    ):
        await callback.answer()
        return
    await _send_code(callback, message, portal_store, org_id, app_settings)


async def _send_code(
    callback: CallbackQuery,
    message: Message,
    portal_store: PortalStore,
    org_id: int,
    app_settings: Settings,
) -> None:
    try:
        code = await portal_store.create_connect_code(org_id, callback.from_user.id)
        org = await portal_store.get_org(org_id)
    except portal.PortalError as exc:
        await callback.answer(
            ru.PORTAL_CALLBACK_FAILED.format(
                reason=ru.PORTAL_ERRORS.get(exc.code, ru.PORTAL_TRY_AGAIN)
            ),
            show_alert=True,
        )
        return
    await callback.answer()
    name = escape(org["name"]) if org else f"#{org_id}"
    try:
        await message.answer(
            ru.PORTAL_CODE.format(
                name=name,
                code=code["code"],
                minutes=portal.CONNECT_CODE_TTL // 60,
                site_url=escape(app_settings.site_url),
            )
        )
    except TelegramAPIError:
        pass
