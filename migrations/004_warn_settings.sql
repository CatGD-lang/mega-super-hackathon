-- 004_warn_settings.sql — настройки наказания при достижении лимита варнов.
-- limit_action: NULL — поведение по умолчанию (мут на лимите, бан сверх лимита,
--   счётчик не обнуляется); 'mute' | 'kick' | 'ban' — выбранное действие на лимите.
-- limit_duration: срок действия в секундах для mute/ban; 0 — брать
--   mute_duration / ban_duration чата.
-- Не зависит от 003: применяется к схеме 001+002. Если колонки уже есть
-- (БД восстановлена из копии), init_db пропускает такие ALTER, см. database.py.

ALTER TABLE chats
    ADD COLUMN limit_action TEXT
    CHECK (limit_action IS NULL OR limit_action IN ('mute', 'kick', 'ban'));

ALTER TABLE chats
    ADD COLUMN limit_duration INTEGER NOT NULL DEFAULT 0
    CHECK (limit_duration >= 0);
