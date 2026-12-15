ALTER TABLE message_feed ADD COLUMN media_extension TEXT;
ALTER TABLE message_feed_edits ADD COLUMN media_extension TEXT;

DROP VIEW message_feed_entries;
CREATE VIEW message_feed_entries AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type,
       media_extension
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url, media, media_type,
       media_extension
FROM message_feed_edits;
