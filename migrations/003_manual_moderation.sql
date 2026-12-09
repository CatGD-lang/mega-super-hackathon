-- 003_manual_moderation.sql — ручная модерация: кого бот видел и журнал наказаний.
-- Время — unix epoch (секунды, UTC). Всё идемпотентно (IF NOT EXISTS): повторный
-- прогон и БД из старых копий безопасны. Существующие таблицы не меняются.
-- Без FK на chats: история наказаний переживает удаление чата, как events.

-- Участники, которых бот видел в чате: нужны, чтобы найти человека по @нику.
-- joined_at заполняется при вступлении (chat_member / служебное сообщение).
CREATE TABLE IF NOT EXISTS seen_users (
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    username   TEXT,
    full_name  TEXT    NOT NULL DEFAULT '',
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    joined_at  INTEGER,
    PRIMARY KEY (chat_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_seen_users_username
    ON seen_users(chat_id, username COLLATE NOCASE)
    WHERE username IS NOT NULL;

-- Все наказания: и автоматические из конвейера, и ручные. Причины и события
-- не дублируются: подробности нарушения лежат в events (event_id).
-- until NULL — бессрочно (для warn и kick не используется).
CREATE TABLE IF NOT EXISTS punishments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    kind         TEXT    NOT NULL CHECK (kind IN ('mute', 'ban', 'kick', 'warn')),
    until        INTEGER,
    source       TEXT    NOT NULL CHECK (source IN ('auto', 'manual')),
    moderator_id INTEGER,
    reason       TEXT    NOT NULL DEFAULT '',
    event_id     INTEGER REFERENCES events(id) ON DELETE SET NULL,
    created_at   INTEGER NOT NULL,
    revoked_at   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_punishments_chat_user
    ON punishments(chat_id, user_id, kind);

CREATE INDEX IF NOT EXISTS idx_punishments_chat_created
    ON punishments(chat_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_punishments_event
    ON punishments(event_id)
    WHERE event_id IS NOT NULL;
