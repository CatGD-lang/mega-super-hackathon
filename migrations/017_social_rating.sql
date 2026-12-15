CREATE INDEX IF NOT EXISTS idx_punishments_user_created
    ON punishments(user_id, created_at, id);

CREATE TABLE IF NOT EXISTS rating_settings (
    chat_id INTEGER PRIMARY KEY,
    lookup_enabled INTEGER NOT NULL DEFAULT 1 CHECK (lookup_enabled IN (0, 1)),
    join_enabled INTEGER NOT NULL DEFAULT 0 CHECK (join_enabled IN (0, 1))
);

CREATE TABLE IF NOT EXISTS rating_first_joins (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

INSERT OR IGNORE INTO rating_first_joins(chat_id, user_id)
    SELECT chat_id, user_id FROM seen_users WHERE joined_at IS NOT NULL;
