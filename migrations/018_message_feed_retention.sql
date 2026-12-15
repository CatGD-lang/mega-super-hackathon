-- One global budget: originals + edits, across all chats and organizations.
CREATE TABLE message_feed_budget (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    total INTEGER NOT NULL,
    max_rows INTEGER NOT NULL,
    trim_batch INTEGER NOT NULL
);
INSERT INTO message_feed_budget
SELECT 1, (SELECT count(*) FROM message_feed) + (SELECT count(*) FROM message_feed_edits),
       20000, 100;

-- Select victims once, before either table changes. Also handle upgrades
-- from a database that is already larger than the new budget.
CREATE TABLE message_feed_trim (
    is_edit INTEGER NOT NULL,
    entry_id INTEGER NOT NULL,
    PRIMARY KEY (is_edit, entry_id)
) WITHOUT ROWID;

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

UPDATE message_feed_budget SET total = total WHERE id = 1;
CREATE INDEX idx_message_feed_chat_time ON message_feed(chat_id, org_id, created_at, message_id);

-- Listing does not pass BLOBs through the UNION or sort; media has its own endpoint.
CREATE VIEW message_feed_list AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL AS has_media
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media IS NOT NULL
FROM message_feed_edits;
