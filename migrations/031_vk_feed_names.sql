CREATE TABLE vk_feed_names (
    bot_id INTEGER NOT NULL,
    org_id INTEGER NOT NULL REFERENCES portal_orgs(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL CHECK (user_id > 0 AND user_id < 2000000000),
    full_name TEXT,
    checked_at INTEGER NOT NULL,
    PRIMARY KEY (bot_id, org_id, user_id)
);

CREATE INDEX idx_vk_feed_names_checked ON vk_feed_names(bot_id, checked_at);
