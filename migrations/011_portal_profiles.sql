-- 011_portal_profiles.sql — отображаемое имя аккаунта из Telegram-профиля.
-- Имя пишется только из доверенного Telegram update (бот в ЛС, /start):
-- веб-форма не может подставить произвольную подпись. Время — unix epoch (UTC).
-- Пустая строка вместо NULL — проще собирать display_name без COALESCE.

CREATE TABLE IF NOT EXISTS portal_profiles (
    telegram_id INTEGER PRIMARY KEY,
    first_name  TEXT    NOT NULL DEFAULT '',
    last_name   TEXT    NOT NULL DEFAULT '',
    updated_at  INTEGER NOT NULL
);
