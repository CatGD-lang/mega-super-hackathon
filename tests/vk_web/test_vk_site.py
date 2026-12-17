"""Статический контракт сайта для VK: без браузера, сети и Node.

Сайт — единственное место, где платформа видна пользователю, поэтому
проверяем исходники разделов: формы входа и регистрации, бейджи платформы,
read-only карантин, явные эффекты действий ленты и непрозрачные ID.
"""

import re
from pathlib import Path

SITE = Path(__file__).resolve().parents[2] / "web" / "site"
JS = SITE / "assets" / "js"

PUBLIC_ERROR_CODES = {"forbidden", "no_rights", "chat_moved", "unsupported", "unconfirmed"}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def portal_js() -> str:
    return read(JS / "portal.js")


def live(name: str) -> str:
    return read(JS / "live" / name)


def test_vk_register_sends_provider_id_and_connect_code() -> None:
    """VK-регистрация шлёт user_id и код подключения одним запросом."""
    text = portal_js()
    assert 'body.platform = "vk";' in text
    assert "body.user_id = userId;" in text
    assert "body.code = code;" in text
    # Legacy-ветка Telegram: прежнее тело без code и без platform.
    assert "body.telegram_id = userId;" in text
    assert 'body.platform = "telegram"' not in text
    assert "body.code = code;" in text.split("} else {")[0]


def test_vk_register_does_not_redeem_code_twice() -> None:
    """Код подключения VK тратится на сервере: второго /auth/redeem нет."""
    text = portal_js()
    vk_return = text.index("if (vk) return { codeError: null, redeemed: true };")
    redeem = text.index('request("POST", "/auth/redeem", { code: code })')
    assert vk_return < redeem
    # Telegram по-прежнему применяет код отдельным запросом после регистрации.
    assert "if (!code) return { codeError: null, redeemed: false };" in text


def test_login_accepts_id_email_and_vk_prefix_without_platform_field() -> None:
    """Одно поле входа: число — Telegram, vk:<ID> — VK, email — по аккаунту."""
    text = portal_js()
    assert 'request("POST", "/auth/login", {' in text
    assert "login: login," in text
    html = read(SITE / "portal.html")
    assert 'id="login"' in html
    assert "vk:123456789" in html
    # Платформу для числового входа выбирает сервер, а не скрытый селектор.
    assert 'id="login-platform"' not in html


def test_register_form_keeps_provider_ids_opaque() -> None:
    """ID провайдера — строка: большие VK ID не должны терять точность."""
    html = read(SITE / "portal.html")
    field = re.search(r'<input id="reg-id"[^>]*>', html)
    assert field is not None
    assert 'type="text"' in field.group(0)
    assert 'type="number"' not in html
    assert "/^[1-9]\\d*$/.test(userId)" in portal_js()


def test_platform_selector_and_account_badges() -> None:
    """Платформа видна в форме регистрации, в кабинете и в таблицах."""
    html = read(SITE / "portal.html")
    assert 'id="reg-platform"' in html
    assert '<option value="vk">VK</option>' in html
    assert 'id="reg-id-label"' in html
    assert 'id="account-platform"' in html
    assert 'id="account-id"' in html
    text = portal_js()
    assert 'profile.platform === "vk" ? "VK" : "Telegram"' in text
    assert '$("#account-platform").textContent = platformName(state.me);' in text
    assert '$("#reg-code").required = vk;' in text
    shield = read(JS / "shield-api.js")
    assert 'return platform === "vk" ? "VK" : "Telegram";' in shield
    assert "platformLabel: platformLabel," in shield


def test_members_and_people_show_platform() -> None:
    """Участники, пользователи и чаты подписаны платформой."""
    users = live("users.js")
    assert "function platformId(item, id)" in users
    assert "api.platformLabel" in users
    assert "api.platformLabel(chat.platform)" in live("integrations.js")


def test_quarantine_screen_is_read_only() -> None:
    """Карантин — только просмотр: ни кнопки удаления, ни опроса статусов."""
    text = live("quarantine.js")
    assert "Очередь только для чтения" in text
    assert "Удалить" not in text
    assert "data-action" not in text
    assert "/actions" not in text
    assert 'method: "POST"' not in text
    assert "setTimeout" not in text
    assert "setInterval" not in text
    assert "подтвердить или отклонить сообщение можно в боте" in text


def test_quarantine_link_is_only_the_exact_server_feed_url() -> None:
    """VK-ссылка берётся из feed_url сервера и проверяется до отрисовки."""
    text = live("quarantine.js")
    assert 'if (item.platform === "vk") return null;' in text
    assert 'api.can(me, "moderate")' in text
    assert 'typeof item.feed_url !== "string"' in text
    assert 'url.pathname !== "/messages.html"' in text
    assert "query.size !== 4" in text
    assert '!/^[1-9]\\d*$/.test(query.get("created_at"))' in text
    assert (
        'ui.linkButton(url.pathname + url.search, "Открыть оригинал в ленте", "secondary")' in text
    )
    # Единственная ссылка t.me/c строится только после проверки платформы.
    assert text.count("https://t.me/c/") == 1


def test_feed_actions_confirm_vk_effect_and_never_optimistic() -> None:
    """Успех VK-действия показывается только с подтверждённым эффектом."""
    text = live("messages.js")
    assert (
        'if (action === "delete") return effect === "deleted" || effect === "already_absent";'
        in text
    )
    assert 'if (action === "kick" || action === "pin") return effect === "native";' in text
    assert 'effect === "emulated"' in text
    assert "В очереди — результат не подтверждён" in text
    assert "Результат неизвестен — проверьте исходный чат" in text
    assert "Локальный мут на 1 час" in text
    assert "Локальный бан" in text
    assert 'status === "queued" || status === "running"' in text
    # 202 — только постановка в очередь: id ответа ещё не успех.
    assert 'data && typeof data.id === "string"' in text


def test_public_action_error_codes_are_allowlisted() -> None:
    """Клиент показывает только публичные коды ошибок действий."""
    text = live("messages.js")
    block = text[text.index("var ACTION_ERROR_TEXT = {") :]
    block = block[: block.index("};")]
    assert set(re.findall(r"^\s*([a-z_]+):", block, re.MULTILINE)) == PUBLIC_ERROR_CODES
    assert 'ACTION_ERROR_TEXT[code] || "Действие не выполнено"' in text


def test_vk_actions_hide_what_the_server_does_not_grant() -> None:
    """Кнопки действий VK берутся из chat.capabilities.actions; unpin скрыт."""
    text = live("messages.js")
    assert 'if (chat.platform !== "vk") addButton("unpin"' in text
    assert 'return action !== "unpin" && chat.actions.indexOf(action) !== -1;' in text
    assert "Array.isArray(chat.capabilities.actions)" in text
    assert 'return me.platform !== "vk";' in text


def test_no_telegram_links_for_vk() -> None:
    """Ссылки t.me не строятся для VK-сообщений."""
    text = live("messages.js")
    assert ('var tgLink = item.platform !== "vk" && messageLink && '
            'new URL(messageLink).origin === "https://t.me";') in text
    assert 'open.href = messageLink;' in text
    assert 'Открыть сообщение в панели' not in text
    quarantine = live("quarantine.js")
    assert 'if (item.platform === "vk") return null;' in quarantine


def test_provider_ids_stay_opaque_strings() -> None:
    """Ни один ID провайдера не приводится к Number в разделах сайта."""
    for path in sorted(JS.rglob("*.js")):
        text = read(path)
        assert "parseInt(" not in text, path.name
        assert re.search(r"Number\([^)\n]*(?:message_id|chat_id|user_id|edit_id)", text) is None, (
            path.name
        )
    for name in ("messages.js", "quarantine.js"):
        assert "function positiveId(value)" in live(name)


def test_scope_reset_redraws_tabs_and_controls() -> None:
    """Смена аккаунта или организации сбрасывает разделы и перерисовывает их."""
    shield = read(JS / "shield-api.js")
    assert 'emit("scope-reset")' in shield
    assert 'window.addEventListener("pageshow"' in shield
    for name in ("messages.js", "quarantine.js"):
        assert 'document.addEventListener("scope-reset", stop)' in live(name)
    assert "announceScope();" in portal_js()
