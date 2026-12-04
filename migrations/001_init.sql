-- 001_init.sql — базовая схема.
-- Время — unix epoch (секунды, UTC). Длительности — секунды.
-- История (warnings, events) намеренно без FK на chats: удаление чата
-- не должно стирать журнал нарушений.

CREATE TABLE IF NOT EXISTS chats (
    chat_id              INTEGER PRIMARY KEY,
    title                TEXT,
    enabled              INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    mode                 TEXT    NOT NULL DEFAULT 'review'
                         CHECK (mode IN ('off', 'review', 'auto')),
    review_threshold     INTEGER NOT NULL DEFAULT 30
                         CHECK (review_threshold BETWEEN 0 AND 100),
    block_threshold      INTEGER NOT NULL DEFAULT 70
                         CHECK (block_threshold BETWEEN 0 AND 100),
    max_warnings         INTEGER NOT NULL DEFAULT 3 CHECK (max_warnings > 0),
    mute_duration        INTEGER NOT NULL DEFAULT 3600 CHECK (mute_duration >= 0),
    ban_duration         INTEGER NOT NULL DEFAULT 0 CHECK (ban_duration >= 0),
    log_channel_id       INTEGER,
    first_message_action TEXT    NOT NULL DEFAULT 'review'
                         CHECK (first_message_action IN ('none', 'review', 'block')),
    edit_policy          TEXT    NOT NULL DEFAULT 'reanalyze'
                         CHECK (edit_policy IN ('ignore', 'reanalyze', 'delete')),
    created_at           INTEGER NOT NULL,
    updated_at           INTEGER NOT NULL,
    CHECK (review_threshold <= block_threshold)
);

CREATE TABLE IF NOT EXISTS chat_filters (
    chat_id      INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
    detector     TEXT    NOT NULL,
    enabled      INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    weight       REAL    NOT NULL DEFAULT 1.0 CHECK (weight >= 0),
    threshold    INTEGER CHECK (threshold IS NULL OR threshold BETWEEN 0 AND 100),
    options_json TEXT    NOT NULL DEFAULT '{}',
    PRIMARY KEY (chat_id, detector)
);

CREATE TABLE IF NOT EXISTS whitelist (
    chat_id    INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    added_by   INTEGER,
    reason     TEXT    NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS warnings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    moderator_id INTEGER,
    rule_id      TEXT,
    reason       TEXT    NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER,
    revoked_at   INTEGER
);

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    message_id    INTEGER,
    user_id       INTEGER,
    verdict       TEXT    NOT NULL
                  CHECK (verdict IN ('allow', 'review', 'block')),
    score         INTEGER NOT NULL DEFAULT 0 CHECK (score BETWEEN 0 AND 100),
    findings_json TEXT    NOT NULL DEFAULT '[]',
    action        TEXT    NOT NULL DEFAULT 'none',
    rule_id       TEXT,
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chats_enabled ON chats(enabled);

CREATE INDEX IF NOT EXISTS idx_warnings_chat_user
    ON warnings(chat_id, user_id);

CREATE INDEX IF NOT EXISTS idx_warnings_expires
    ON warnings(expires_at)
    WHERE expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_events_chat_created
    ON events(chat_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_created
    ON events(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_whitelist_chat ON whitelist(chat_id);
