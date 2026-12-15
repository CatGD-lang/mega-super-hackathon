ALTER TABLE message_feed ADD COLUMN via_bot_username TEXT;
ALTER TABLE message_feed_edits ADD COLUMN via_bot_username TEXT;

DROP VIEW message_feed_list;
CREATE VIEW message_feed_list AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL AS has_media, is_content_label, media_type, via_bot_username
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL, is_content_label, media_type, via_bot_username
FROM message_feed_edits;
