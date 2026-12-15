-- Кеш маленькой фотографии, видимой боту в текущем Telegram-профиле.
-- NULL означает, что при последней проверке фото не было доступно.
CREATE TABLE IF NOT EXISTS portal_avatars (
    telegram_id INTEGER PRIMARY KEY REFERENCES portal_accounts(telegram_id) ON DELETE CASCADE,
    photo       BLOB,
    checked_at  INTEGER NOT NULL
);
