-- Presentation feed: received group messages, visible for 12 hours.
CREATE TABLE IF NOT EXISTS message_feed_groups (
    chat_id INTEGER PRIMARY KEY REFERENCES chats(chat_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS message_feed (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    org_id INTEGER NOT NULL,
    chat_title TEXT,
    user_id INTEGER,
    username TEXT,
    created_at INTEGER NOT NULL,
    text TEXT,
    reply_to_message_id INTEGER,
    reply_to_user_id INTEGER,
    reply_to_username TEXT,
    message_url TEXT,
    media BLOB CHECK (media IS NULL OR length(media) <= 10485760),
    media_type TEXT,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_message_feed_expiry ON message_feed(created_at);
