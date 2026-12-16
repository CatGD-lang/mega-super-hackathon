-- The runner verifies the 026 schema and takes the write lock with FKs off.
DROP VIEW message_feed_entries;
DROP VIEW message_feed_list;
DROP TRIGGER message_feed_over_budget;
DROP TRIGGER message_feed_budget_insert;
DROP TRIGGER message_feed_budget_delete;
DROP TRIGGER message_feed_edits_budget_insert;
DROP TRIGGER message_feed_edits_budget_delete;

CREATE TEMP TABLE vk_scope_sequence AS
SELECT name, seq FROM sqlite_sequence WHERE name IN ('pending_deletes', 'message_feed_edits');

CREATE TABLE chats_027 (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    mode TEXT NOT NULL DEFAULT 'review' CHECK (mode IN ('off', 'review', 'auto')),
    review_threshold INTEGER NOT NULL DEFAULT 30 CHECK (review_threshold BETWEEN 0 AND 100),
    block_threshold INTEGER NOT NULL DEFAULT 70 CHECK (block_threshold BETWEEN 0 AND 100),
    max_warnings INTEGER NOT NULL DEFAULT 3 CHECK (max_warnings > 0),
    mute_duration INTEGER NOT NULL DEFAULT 3600 CHECK (mute_duration >= 0),
    ban_duration INTEGER NOT NULL DEFAULT 0 CHECK (ban_duration >= 0),
    log_channel_id INTEGER,
    first_message_action TEXT NOT NULL DEFAULT 'review'
        CHECK (first_message_action IN ('none', 'review', 'block')),
    edit_policy TEXT NOT NULL DEFAULT 'reanalyze'
        CHECK (edit_policy IN ('ignore', 'reanalyze', 'delete')),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    limit_action TEXT CHECK (limit_action IS NULL OR limit_action IN ('mute', 'kick', 'ban')),
    limit_duration INTEGER NOT NULL DEFAULT 0 CHECK (limit_duration >= 0),
    org_id INTEGER,
    added_by INTEGER,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    bot_id INTEGER CHECK (bot_id IS NULL OR (typeof(bot_id) = 'integer' AND bot_id > 0)),
    native_peer_id INTEGER,
    peer_kind TEXT CHECK (peer_kind IN ('dm', 'conversation')),
    CHECK (review_threshold <= block_threshold),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    CHECK (platform != 'vk' OR (bot_id IS NOT NULL AND typeof(native_peer_id) = 'integer'
        AND native_peer_id > 0 AND peer_kind IS NOT NULL)),
    UNIQUE (platform, chat_id)
);
INSERT INTO chats_027
SELECT chat_id, title, enabled, mode, review_threshold, block_threshold, max_warnings,
       mute_duration, ban_duration, log_channel_id, first_message_action, edit_policy,
       created_at, updated_at, limit_action, limit_duration, org_id, added_by,
       'telegram', NULL, NULL, NULL
FROM chats;
DROP TABLE chats;
ALTER TABLE chats_027 RENAME TO chats;
CREATE UNIQUE INDEX idx_chats_vk_peer ON chats(platform, bot_id, native_peer_id)
    WHERE platform = 'vk';
CREATE INDEX idx_chats_enabled ON chats(platform, enabled);
CREATE INDEX idx_chats_org ON chats(platform, org_id);
CREATE INDEX idx_chats_added_by ON chats(platform, added_by);
CREATE INDEX idx_chats_org_chat ON chats(org_id, platform, chat_id);

CREATE TABLE chat_filters_027 (
    chat_id INTEGER NOT NULL,
    detector TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    weight REAL NOT NULL DEFAULT 1.0 CHECK (weight >= 0),
    threshold INTEGER CHECK (threshold IS NULL OR threshold BETWEEN 0 AND 100),
    options_json TEXT NOT NULL DEFAULT '{}',
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (platform, chat_id, detector),
    FOREIGN KEY (platform, chat_id) REFERENCES chats(platform, chat_id) ON DELETE CASCADE
);
INSERT INTO chat_filters_027
SELECT chat_id, detector, enabled, weight, threshold, options_json, 'telegram'
FROM chat_filters ORDER BY rowid;
DROP TABLE chat_filters;
ALTER TABLE chat_filters_027 RENAME TO chat_filters;

CREATE TABLE whitelist_027 (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_by INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (platform, chat_id, user_id),
    FOREIGN KEY (platform, chat_id) REFERENCES chats(platform, chat_id) ON DELETE CASCADE
);
INSERT INTO whitelist_027
SELECT chat_id, user_id, added_by, reason, created_at, 'telegram' FROM whitelist ORDER BY rowid;
DROP TABLE whitelist;
ALTER TABLE whitelist_027 RENAME TO whitelist;
CREATE INDEX idx_whitelist_chat ON whitelist(platform, chat_id);

ALTER TABLE warnings ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk') AND typeof(chat_id) = 'integer'
        AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496));
ALTER TABLE warnings ADD COLUMN org_id INTEGER;
DROP INDEX idx_warnings_chat_user;
DROP INDEX idx_warnings_expires;
CREATE INDEX idx_warnings_chat_user ON warnings(platform, chat_id, user_id);
CREATE INDEX idx_warnings_expires ON warnings(platform, expires_at) WHERE expires_at IS NOT NULL;
CREATE INDEX idx_warnings_org_created ON warnings(org_id, platform, created_at DESC, id DESC);

ALTER TABLE events ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk') AND typeof(chat_id) = 'integer'
        AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496));
ALTER TABLE events ADD COLUMN org_id INTEGER;
ALTER TABLE events ADD COLUMN bot_id INTEGER
    CHECK (bot_id IS NULL OR (typeof(bot_id) = 'integer' AND bot_id > 0));
DROP INDEX idx_events_chat_created;
DROP INDEX idx_events_review_open;
DROP INDEX idx_events_chat_message_created;
CREATE UNIQUE INDEX idx_events_platform_id ON events(platform, id);
CREATE INDEX idx_events_chat_created ON events(platform, chat_id, created_at DESC);
CREATE INDEX idx_events_review_open ON events(platform, chat_id, id DESC) WHERE verdict = 'review';
CREATE INDEX idx_events_review_open_created ON events(platform, chat_id, created_at DESC)
    WHERE verdict = 'review';
CREATE INDEX idx_events_chat_message_created ON events(platform, chat_id, message_id, created_at)
    WHERE message_id IS NOT NULL;
CREATE INDEX idx_events_org_created ON events(org_id, platform, created_at DESC, id DESC);

CREATE TABLE pending_deletes_027 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    delete_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    bot_id INTEGER CHECK (bot_id IS NULL OR (typeof(bot_id) = 'integer' AND bot_id > 0)),
    CHECK (typeof(chat_id) = 'integer'
        AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    CHECK (platform != 'vk' OR bot_id IS NOT NULL)
);
INSERT INTO pending_deletes_027
SELECT id, chat_id, message_id, delete_at, created_at, 'telegram', NULL FROM pending_deletes;
DROP TABLE pending_deletes;
ALTER TABLE pending_deletes_027 RENAME TO pending_deletes;
CREATE INDEX idx_pending_deletes_delete_at ON pending_deletes(platform, delete_at);
CREATE INDEX idx_pending_deletes_bot_due ON pending_deletes(platform, bot_id, delete_at, id);
CREATE UNIQUE INDEX idx_pending_deletes_tg_message ON pending_deletes(platform, chat_id, message_id)
    WHERE platform = 'telegram';
CREATE UNIQUE INDEX idx_pending_deletes_vk_message
    ON pending_deletes(platform, bot_id, chat_id, message_id) WHERE platform = 'vk';

CREATE TABLE seen_users_027 (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    full_name TEXT NOT NULL DEFAULT '',
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    joined_at INTEGER,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id, user_id)
);
INSERT INTO seen_users_027
SELECT chat_id, user_id, username, full_name, first_seen, last_seen, joined_at, 'telegram'
FROM seen_users ORDER BY rowid;
DROP TABLE seen_users;
ALTER TABLE seen_users_027 RENAME TO seen_users;
CREATE INDEX idx_seen_users_username ON seen_users(platform, chat_id, username COLLATE NOCASE)
    WHERE username IS NOT NULL;

ALTER TABLE punishments ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk')
        AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496));
ALTER TABLE punishments ADD COLUMN org_id INTEGER;
ALTER TABLE punishments ADD COLUMN effect TEXT;
DROP INDEX idx_punishments_chat_user;
DROP INDEX idx_punishments_chat_created;
DROP INDEX idx_punishments_event;
DROP INDEX idx_punishments_user_created;
CREATE INDEX idx_punishments_chat_user ON punishments(platform, chat_id, user_id, kind);
CREATE INDEX idx_punishments_chat_user_created ON punishments(platform, chat_id, user_id, created_at DESC);
CREATE INDEX idx_punishments_chat_created ON punishments(platform, chat_id, created_at DESC);
CREATE INDEX idx_punishments_event ON punishments(platform, event_id) WHERE event_id IS NOT NULL;
CREATE INDEX idx_punishments_active ON punishments(platform, chat_id, user_id, until);
CREATE INDEX idx_punishments_user_created ON punishments(platform, user_id, created_at, id);
CREATE INDEX idx_punishments_user_latest ON punishments(platform, user_id, created_at DESC);
CREATE INDEX idx_punishments_org_created ON punishments(org_id, platform, created_at DESC, id DESC);

CREATE TRIGGER punishments_event_scope_insert BEFORE INSERT ON punishments
WHEN NEW.event_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM events WHERE id = NEW.event_id AND platform = NEW.platform AND chat_id = NEW.chat_id
)
BEGIN
    SELECT RAISE(ABORT, 'punishment event scope mismatch');
END;
CREATE TRIGGER punishments_event_scope_update BEFORE UPDATE OF platform, chat_id, event_id ON punishments
WHEN NEW.event_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM events WHERE id = NEW.event_id AND platform = NEW.platform AND chat_id = NEW.chat_id
)
BEGIN
    SELECT RAISE(ABORT, 'punishment event scope mismatch');
END;
CREATE TRIGGER events_punishments_scope_update BEFORE UPDATE OF platform, chat_id ON events
WHEN (OLD.platform != NEW.platform OR OLD.chat_id != NEW.chat_id) AND EXISTS (
    SELECT 1 FROM punishments WHERE platform = OLD.platform AND event_id = OLD.id
)
BEGIN
    SELECT RAISE(ABORT, 'punishment event scope mismatch');
END;

CREATE TABLE staff_027 (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('moderator', 'auditor')),
    added_by INTEGER,
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id, user_id)
);
INSERT INTO staff_027
SELECT chat_id, user_id, role, added_by, created_at, 'telegram' FROM staff ORDER BY rowid;
DROP TABLE staff;
ALTER TABLE staff_027 RENAME TO staff;
CREATE INDEX idx_staff_chat ON staff(platform, chat_id, role);

CREATE TABLE chat_rules_027 (
    chat_id INTEGER NOT NULL,
    text TEXT NOT NULL CHECK (length(text) > 0),
    updated_by INTEGER,
    updated_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id)
);
INSERT INTO chat_rules_027
SELECT chat_id, text, updated_by, updated_at, 'telegram' FROM chat_rules ORDER BY rowid;
DROP TABLE chat_rules;
ALTER TABLE chat_rules_027 RENAME TO chat_rules;

ALTER TABLE reports ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk')
        AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496));
DROP INDEX idx_reports_reporter;
CREATE INDEX idx_reports_reporter ON reports(platform, chat_id, reporter_id, created_at DESC);

CREATE TABLE immunities_027 (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    until INTEGER NOT NULL,
    granted_by INTEGER,
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id, user_id)
);
INSERT INTO immunities_027
SELECT chat_id, user_id, until, granted_by, created_at, 'telegram' FROM immunities ORDER BY rowid;
DROP TABLE immunities;
ALTER TABLE immunities_027 RENAME TO immunities;
CREATE INDEX idx_immunities_until ON immunities(platform, until);

CREATE TABLE lockdowns_027 (
    chat_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('ro', 'raid')),
    until INTEGER,
    permissions_json TEXT,
    kicked INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    CHECK (platform != 'vk' OR permissions_json IS NULL),
    PRIMARY KEY (platform, chat_id, kind)
);
INSERT INTO lockdowns_027
SELECT chat_id, kind, until, permissions_json, kicked, created_by, created_at, 'telegram'
FROM lockdowns ORDER BY rowid;
DROP TABLE lockdowns;
ALTER TABLE lockdowns_027 RENAME TO lockdowns;
CREATE INDEX idx_lockdowns_until ON lockdowns(platform, until);

CREATE TABLE incident_texts_027 (
    event_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, event_id),
    FOREIGN KEY (platform, event_id) REFERENCES events(platform, id) ON DELETE CASCADE
);
INSERT INTO incident_texts_027
SELECT event_id, chat_id, text, created_at, 'telegram' FROM incident_texts ORDER BY rowid;
DROP TABLE incident_texts;
ALTER TABLE incident_texts_027 RENAME TO incident_texts;
CREATE INDEX idx_incident_texts_created ON incident_texts(platform, created_at);

CREATE TABLE portal_accounts_027 (
    telegram_id INTEGER NOT NULL,
    password_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    email TEXT,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (platform, telegram_id)
);
INSERT INTO portal_accounts_027
SELECT telegram_id, password_hash, created_at, email, 'telegram' FROM portal_accounts ORDER BY rowid;
DROP TABLE portal_accounts;
ALTER TABLE portal_accounts_027 RENAME TO portal_accounts;
CREATE UNIQUE INDEX idx_portal_accounts_email ON portal_accounts(lower(email));

ALTER TABLE portal_orgs ADD COLUMN owner_platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (owner_platform IN ('telegram', 'vk'));
DROP INDEX idx_portal_orgs_owner;
CREATE INDEX idx_portal_orgs_owner ON portal_orgs(owner_platform, owner_telegram_id);

CREATE TABLE portal_members_027 (
    org_id INTEGER NOT NULL REFERENCES portal_orgs(id) ON DELETE CASCADE,
    telegram_id INTEGER NOT NULL,
    role_key TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (org_id, platform, telegram_id)
);
INSERT INTO portal_members_027
SELECT org_id, telegram_id, role_key, created_at, 'telegram' FROM portal_members ORDER BY rowid;
DROP TABLE portal_members;
ALTER TABLE portal_members_027 RENAME TO portal_members;
CREATE INDEX idx_portal_members_account ON portal_members(platform, telegram_id, org_id);

ALTER TABLE portal_codes ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk'));
CREATE INDEX idx_portal_codes_org ON portal_codes(org_id);
CREATE INDEX idx_portal_codes_connect ON portal_codes(platform, telegram_id, expires_at)
    WHERE kind = 'connect';

ALTER TABLE portal_sessions ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk'));
DROP INDEX idx_portal_sessions_account;
CREATE INDEX idx_portal_sessions_account ON portal_sessions(platform, telegram_id);
CREATE INDEX idx_portal_sessions_expires ON portal_sessions(expires_at);

CREATE TABLE portal_profiles_027 (
    telegram_id INTEGER NOT NULL,
    first_name TEXT NOT NULL DEFAULT '',
    last_name TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (platform, telegram_id)
);
INSERT INTO portal_profiles_027
SELECT telegram_id, first_name, last_name, updated_at, 'telegram' FROM portal_profiles ORDER BY rowid;
DROP TABLE portal_profiles;
ALTER TABLE portal_profiles_027 RENAME TO portal_profiles;

CREATE TABLE portal_avatars_027 (
    telegram_id INTEGER NOT NULL,
    photo BLOB,
    checked_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (platform, telegram_id),
    FOREIGN KEY (platform, telegram_id) REFERENCES portal_accounts(platform, telegram_id)
        ON DELETE CASCADE
);
INSERT INTO portal_avatars_027
SELECT telegram_id, photo, checked_at, 'telegram' FROM portal_avatars ORDER BY rowid;
DROP TABLE portal_avatars;
ALTER TABLE portal_avatars_027 RENAME TO portal_avatars;

CREATE TABLE chat_roles_027 (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    is_admin INTEGER NOT NULL CHECK (is_admin IN (0, 1)),
    checked_at INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id, user_id)
);
INSERT INTO chat_roles_027
SELECT chat_id, user_id, status, is_admin, checked_at, 'telegram' FROM chat_roles ORDER BY rowid;
DROP TABLE chat_roles;
ALTER TABLE chat_roles_027 RENAME TO chat_roles;

CREATE TABLE rating_settings_027 (
    chat_id INTEGER NOT NULL,
    lookup_enabled INTEGER NOT NULL DEFAULT 1 CHECK (lookup_enabled IN (0, 1)),
    join_enabled INTEGER NOT NULL DEFAULT 0 CHECK (join_enabled IN (0, 1)),
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id)
);
INSERT INTO rating_settings_027
SELECT chat_id, lookup_enabled, join_enabled, 'telegram' FROM rating_settings ORDER BY rowid;
DROP TABLE rating_settings;
ALTER TABLE rating_settings_027 RENAME TO rating_settings;

CREATE TABLE rating_first_joins_027 (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id, user_id)
);
INSERT INTO rating_first_joins_027
SELECT chat_id, user_id, 'telegram' FROM rating_first_joins ORDER BY rowid;
DROP TABLE rating_first_joins;
ALTER TABLE rating_first_joins_027 RENAME TO rating_first_joins;

CREATE TABLE message_feed_groups_027 (
    chat_id INTEGER NOT NULL,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    PRIMARY KEY (platform, chat_id),
    FOREIGN KEY (platform, chat_id) REFERENCES chats(platform, chat_id) ON DELETE CASCADE
);
INSERT INTO message_feed_groups_027
SELECT chat_id, 'telegram' FROM message_feed_groups ORDER BY rowid;
DROP TABLE message_feed_groups;
ALTER TABLE message_feed_groups_027 RENAME TO message_feed_groups;

CREATE TABLE message_feed_027 (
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
    media_extension TEXT,
    is_content_label INTEGER NOT NULL DEFAULT 0,
    via_bot_username TEXT,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    native_message_id INTEGER,
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    PRIMARY KEY (platform, chat_id, message_id)
);
INSERT INTO message_feed_027(rowid, chat_id, message_id, org_id, chat_title, user_id, username,
    created_at, text, reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
    media, media_type, media_extension, is_content_label, via_bot_username, platform, native_message_id)
SELECT rowid, chat_id, message_id, org_id, chat_title, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type,
       media_extension, is_content_label, via_bot_username, 'telegram', NULL
FROM message_feed ORDER BY rowid;
DROP TABLE message_feed;
ALTER TABLE message_feed_027 RENAME TO message_feed;
CREATE INDEX idx_message_feed_expiry ON message_feed(platform, created_at);
CREATE INDEX idx_message_feed_trim_created ON message_feed(created_at);
CREATE INDEX idx_message_feed_chat_time ON message_feed(org_id, platform, chat_id, created_at, message_id);

CREATE TABLE message_feed_edits_027 (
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
    media_extension TEXT,
    is_content_label INTEGER NOT NULL DEFAULT 0,
    via_bot_username TEXT,
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform IN ('telegram', 'vk')),
    provider_revision TEXT,
    CHECK ((platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    CHECK (platform = 'vk' OR provider_revision IS NULL),
    UNIQUE (platform, chat_id, message_id, org_id, created_at, revision_key)
);
INSERT INTO message_feed_edits_027
SELECT id, chat_id, message_id, org_id, chat_title, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type,
       revision_key, media_extension, is_content_label, via_bot_username, 'telegram', NULL
FROM message_feed_edits;
DROP TABLE message_feed_edits;
ALTER TABLE message_feed_edits_027 RENAME TO message_feed_edits;
CREATE INDEX idx_message_feed_edits_expiry ON message_feed_edits(platform, created_at);
CREATE INDEX idx_message_feed_edits_trim_created ON message_feed_edits(created_at);
CREATE INDEX idx_message_feed_edits_chat
    ON message_feed_edits(org_id, platform, chat_id, created_at DESC, message_id, id);
CREATE UNIQUE INDEX idx_message_feed_edits_provider_revision
    ON message_feed_edits(platform, chat_id, message_id, provider_revision)
    WHERE provider_revision IS NOT NULL;

INSERT INTO sqlite_sequence(name, seq)
SELECT saved.name, saved.seq FROM vk_scope_sequence saved
WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence current WHERE current.name = saved.name);
UPDATE sqlite_sequence SET seq = MAX(seq, (
    SELECT saved.seq FROM vk_scope_sequence saved WHERE saved.name = sqlite_sequence.name
)) WHERE name IN (SELECT name FROM vk_scope_sequence);
DROP TABLE vk_scope_sequence;

DELETE FROM message_feed_trim;
INSERT INTO message_feed_budget(id, total, max_rows, trim_batch)
VALUES (1, (SELECT count(*) FROM message_feed) + (SELECT count(*) FROM message_feed_edits), 20000, 100)
ON CONFLICT(id) DO UPDATE SET total = excluded.total, max_rows = 20000, trim_batch = 100;

CREATE TRIGGER message_feed_over_budget AFTER UPDATE OF total ON message_feed_budget
WHEN NEW.total > NEW.max_rows AND OLD.total <= NEW.total
BEGIN
    INSERT INTO message_feed_trim
    SELECT is_edit, entry_id FROM (
        SELECT 0 AS is_edit, rowid AS entry_id, created_at FROM (
            SELECT rowid, created_at FROM message_feed ORDER BY created_at, rowid
            LIMIT MAX(NEW.trim_batch, NEW.total - NEW.max_rows)
        )
        UNION ALL
        SELECT 1, id, created_at FROM (
            SELECT id, created_at FROM message_feed_edits ORDER BY created_at, id
            LIMIT MAX(NEW.trim_batch, NEW.total - NEW.max_rows)
        )
    ) ORDER BY created_at, is_edit, entry_id
    LIMIT MAX(NEW.trim_batch, NEW.total - NEW.max_rows);
    DELETE FROM message_feed WHERE rowid IN (SELECT entry_id FROM message_feed_trim WHERE is_edit = 0);
    DELETE FROM message_feed_edits WHERE id IN (SELECT entry_id FROM message_feed_trim WHERE is_edit = 1);
    DELETE FROM message_feed_trim;
END;
CREATE TRIGGER message_feed_budget_insert AFTER INSERT ON message_feed
BEGIN
    UPDATE message_feed_budget SET total = total + 1 WHERE id = 1;
END;
CREATE TRIGGER message_feed_edits_budget_insert AFTER INSERT ON message_feed_edits
BEGIN
    UPDATE message_feed_budget SET total = total + 1 WHERE id = 1;
END;
CREATE TRIGGER message_feed_budget_delete AFTER DELETE ON message_feed
BEGIN
    UPDATE message_feed_budget SET total = total - 1 WHERE id = 1;
END;
CREATE TRIGGER message_feed_edits_budget_delete AFTER DELETE ON message_feed_edits
BEGIN
    UPDATE message_feed_budget SET total = total - 1 WHERE id = 1;
END;

CREATE VIEW message_feed_entries AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type,
       media_extension, is_content_label, via_bot_username, platform
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type,
       media_extension, is_content_label, via_bot_username, platform
FROM message_feed_edits;

CREATE VIEW message_feed_list AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL AS has_media, is_content_label, media_type, via_bot_username,
       media_extension, platform
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL, is_content_label, media_type, via_bot_username, media_extension, platform
FROM message_feed_edits;

ALTER TABLE feed_actions ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (platform IN ('telegram', 'vk')
        AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496));
ALTER TABLE feed_actions ADD COLUMN actor_platform TEXT NOT NULL DEFAULT 'telegram'
    CHECK (actor_platform IN ('telegram', 'vk'));
ALTER TABLE feed_actions ADD COLUMN bot_id INTEGER
    CHECK ((platform = 'telegram' AND bot_id IS NULL) OR (typeof(bot_id) = 'integer' AND bot_id > 0));
ALTER TABLE feed_actions ADD COLUMN effect TEXT;
ALTER TABLE feed_actions ADD COLUMN lease_expires_at INTEGER;
DROP INDEX idx_feed_actions_active;
DROP INDEX idx_feed_actions_release_active;
DROP INDEX idx_feed_actions_queue;
DROP INDEX idx_feed_actions_actor;
CREATE UNIQUE INDEX idx_feed_actions_active ON feed_actions(org_id, platform, chat_id, message_id, action)
    WHERE status IN ('queued', 'running');
CREATE UNIQUE INDEX idx_feed_actions_release_active ON feed_actions(platform, punishment_id)
    WHERE punishment_id IS NOT NULL AND status IN ('queued', 'running');
CREATE INDEX idx_feed_actions_queue ON feed_actions(platform, bot_id, status, created_at, id);
CREATE INDEX idx_feed_actions_status_created ON feed_actions(platform, status, created_at, id);
CREATE INDEX idx_feed_actions_actor ON feed_actions(org_id, actor_platform, actor_telegram_id, created_at);

CREATE TABLE vk_chat_id_counter (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_chat_id INTEGER NOT NULL
);
INSERT INTO vk_chat_id_counter(id, next_chat_id) VALUES (1, -4503599627370496);
