-- Durable queue for human moderation actions on message-feed rows.
--
-- The website only enqueues work here; the bot process is the single
-- consumer that talks to Telegram. An action is terminal after one attempt:
-- a failed or unconfirmed outcome is never retried automatically.
CREATE TABLE IF NOT EXISTS feed_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    org_id INTEGER NOT NULL,
    actor_telegram_id INTEGER NOT NULL,
    action TEXT NOT NULL
        CHECK (action IN ('mute', 'ban', 'kick', 'pin', 'unpin', 'delete')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'unknown')),
    -- Snapshot of the feed row author at enqueue time (execution re-reads it).
    target_user_id INTEGER,
    -- SHA-256 (hex) of the portal session token at enqueue time; the bot
    -- revalidates that session is alive and still bound to this org.
    session_digest TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    claimed_at INTEGER,
    error_code TEXT,
    request_id TEXT
);

-- Repeat clicks: at most one not-yet-finished action per message/kind/org.
-- Finished rows stay for audit and do not block a later explicit action.
CREATE UNIQUE INDEX IF NOT EXISTS idx_feed_actions_active
    ON feed_actions(org_id, chat_id, message_id, action)
    WHERE status IN ('queued', 'running');

-- Consumer claim order and terminal-status queries.
CREATE INDEX IF NOT EXISTS idx_feed_actions_queue
    ON feed_actions(status, created_at, id);

-- Status polling by the actor and per-actor rate limiting.
CREATE INDEX IF NOT EXISTS idx_feed_actions_actor
    ON feed_actions(org_id, actor_telegram_id, created_at);
