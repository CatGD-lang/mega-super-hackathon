-- 014_portal_email.sql — email аккаунта сайта как второй идентификатор входа.
-- Колонка nullable: аккаунты, созданные до почты, остаются без email и
-- входят по Telegram ID. Новые регистрации пишут email обязательно (это
-- проверяет app/services/portal.py), хранится каноническая форма (trim+lower).
ALTER TABLE portal_accounts ADD COLUMN email TEXT;

-- Уникальность email. SQLite допускает много NULL (старые аккаунты), поэтому
-- обычный UNIQUE-индекс подходит. Регистр уже приведён при записи, но
-- индекс по lower(email) страхует и строки, попавшие в БД мимо сервиса.
CREATE UNIQUE INDEX IF NOT EXISTS idx_portal_accounts_email
    ON portal_accounts(lower(email));
