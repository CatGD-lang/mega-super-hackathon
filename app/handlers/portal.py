"""Личные сообщения бота: организации и коды подключения к панели.

В группе бот занимается модерацией, а в ЛС — порталом «Щит-Контур»:
по ``/start`` показывает Telegram ID (идентичность на сайте) и две кнопки.
Кнопки — inline-callback с префиксом ``portal:``:

* ``portal:create`` — создать организацию (до 10 на владельца);
* ``portal:code`` — код подключения: сразу, если организация одна,
  или через выбор ``portal:code:<org_id>``.

Код одноразовый, живёт 5 минут, генерируется только владельцу организации.
Погашается на сайте при регистрации или после входа.
"""

from __future__ import annotations

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from app.services import portal
from app.texts import ru
from app.utils.settings import Settings

CALLBACK_PREFIX = "portal"


def build_router() -> Router:
    router = Router(name="portal")
    router.callback_query.register(on_create, F.data == f"{CALLBACK_PREFIX}:create")
    router.callback_query.register(on_code, F.data == f"{CALLBACK_PREFIX}:code")
    router.callback_query.register(on_code_org, F.data.startswith(f"{CALLBACK_PREFIX}:code:"))
    return router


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
        ]
    )


async def on_create(
    callback: CallbackQuery, db: aiosqlite.Connection, app_settings: Settings
) -> None:
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return
    try:
        org = await portal.create_org(db, callback.from_user.id)
    except portal.PortalError as exc:
        if exc.code == "org_limit":
            await callback.answer(
                ru.PORTAL_ORG_LIMIT.format(limit=portal.MAX_ORGS_PER_OWNER),
                show_alert=True,
            )
        else:
            await callback.answer(
                ru.PORTAL_CALLBACK_FAILED.format(reason=str(exc)), show_alert=True
            )
        return
    await callback.answer()
    try:
        await callback.message.answer(
            ru.PORTAL_ORG_CREATED.format(
                name=org["name"], org_id=org["id"], site_url=app_settings.site_url
            )
        )
    except TelegramAPIError:
        pass


async def on_code(
    callback: CallbackQuery, db: aiosqlite.Connection, app_settings: Settings
) -> None:
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return
    orgs = await portal.list_orgs(db, callback.from_user.id)
    if not orgs:
        await callback.answer(ru.PORTAL_NO_ORGS, show_alert=True)
        return
    if len(orgs) == 1:
        await _send_code(callback, db, int(orgs[0]["id"]), app_settings)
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
        await callback.message.answer(
            ru.PORTAL_CODE_CHOOSE,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    except TelegramAPIError:
        pass


async def on_code_org(
    callback: CallbackQuery, db: aiosqlite.Connection, app_settings: Settings
) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer()
        return
    await _send_code(callback, db, int(parts[2]), app_settings)


async def _send_code(
    callback: CallbackQuery,
    db: aiosqlite.Connection,
    org_id: int,
    app_settings: Settings,
) -> None:
    if callback.from_user is None or callback.message is None:
        await callback.answer()
        return
    try:
        code = await portal.create_connect_code(db, org_id, callback.from_user.id)
        org = await portal.get_org(db, org_id)
    except portal.PortalError as exc:
        await callback.answer(ru.PORTAL_CALLBACK_FAILED.format(reason=str(exc)), show_alert=True)
        return
    await callback.answer()
    name = org["name"] if org else f"#{org_id}"
    try:
        await callback.message.answer(
            ru.PORTAL_CODE.format(
                name=name,
                code=code["code"],
                minutes=portal.CONNECT_CODE_TTL // 60,
                site_url=app_settings.site_url,
            )
        )
    except TelegramAPIError:
        pass
