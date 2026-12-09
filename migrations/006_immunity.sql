-- 006_immunity.sql — временный иммунитет участника (команда /un).
-- Пока until > now, автоматическая модерация пользователя не трогает.
-- Время — unix epoch (секунды, UTC). Без FK на chats: запись временная.
-- Только CREATE ... IF NOT EXISTS: идемпотентна, не зависит от 003-005,
-- применима к старой БД (001+002) и к БД с уже созданной таблицей.
-- Стоп-слова чата отдельной таблицы не требуют: они лежат в
-- chat_filters.options_json (detector = 'stopwords').

CREATE TABLE IF NOT EXISTS immunities (
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    until      INTEGER NOT NULL,
    granted_by INTEGER,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_immunities_until ON immunities(until);
