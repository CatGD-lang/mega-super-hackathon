-- SQLite cannot extend a CHECK constraint in place. Preserve queue history and IDs.
ALTER TABLE feed_actions RENAME TO feed_actions_legacy;

CREATE TABLE feed_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    org_id INTEGER NOT NULL,
    actor_telegram_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (
        action IN ('mute', 'ban', 'kick', 'pin', 'unpin', 'delete', 'unmute', 'unban')
    ),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'unknown')),
    target_user_id INTEGER,
    session_digest TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    claimed_at INTEGER,
    error_code TEXT,
    request_id TEXT,
    punishment_id INTEGER,
    CHECK (action NOT IN ('unmute', 'unban') OR punishment_id IS NOT NULL)
);

INSERT INTO feed_actions SELECT *, NULL FROM feed_actions_legacy;
INSERT INTO sqlite_sequence(name, seq)
SELECT 'feed_actions', 0 WHERE NOT EXISTS (
    SELECT 1 FROM sqlite_sequence WHERE name = 'feed_actions'
);
UPDATE sqlite_sequence
SET seq = max(seq, coalesce((SELECT seq FROM sqlite_sequence
                             WHERE name = 'feed_actions_legacy'), 0))
WHERE name = 'feed_actions';
DROP TABLE feed_actions_legacy;

CREATE UNIQUE INDEX idx_feed_actions_active
    ON feed_actions(org_id, chat_id, message_id, action)
    WHERE status IN ('queued', 'running');
CREATE INDEX idx_feed_actions_queue ON feed_actions(status, created_at, id);
CREATE INDEX idx_feed_actions_actor ON feed_actions(org_id, actor_telegram_id, created_at);
CREATE UNIQUE INDEX idx_feed_actions_release_active ON feed_actions(punishment_id)
    WHERE punishment_id IS NOT NULL AND status IN ('queued', 'running');
