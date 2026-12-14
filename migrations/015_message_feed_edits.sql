CREATE TABLE message_feed_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    revision_key TEXT NOT NULL,
    UNIQUE (chat_id, message_id, org_id, created_at, revision_key)
);

CREATE INDEX idx_message_feed_edits_expiry ON message_feed_edits(created_at);
CREATE INDEX idx_message_feed_edits_chat ON message_feed_edits(chat_id, org_id, created_at DESC);

CREATE VIEW message_feed_entries AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type
FROM message_feed_edits;
