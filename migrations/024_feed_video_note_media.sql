-- Older video notes had no MIME in the Telegram payload. Only reclassify
-- generated video-note cards whose stored bytes have an MP4 header.
UPDATE message_feed
SET media_type = 'video/mp4', media_extension = 'mp4'
WHERE is_content_label = 1 AND text = 'Видеосообщение'
  AND media_type = 'application/octet-stream' AND media_extension IS NULL
  AND substr(media, 5, 4) = X'66747970';

UPDATE message_feed_edits
SET media_type = 'video/mp4', media_extension = 'mp4'
WHERE is_content_label = 1 AND text = 'Видеосообщение'
  AND media_type = 'application/octet-stream' AND media_extension IS NULL
  AND substr(media, 5, 4) = X'66747970';

DROP VIEW message_feed_list;
CREATE VIEW message_feed_list AS
SELECT 0 AS edit_id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL AS has_media, is_content_label, media_type
FROM message_feed
UNION ALL
SELECT id, chat_id, message_id, org_id, user_id, username, created_at, text,
       reply_to_message_id, reply_to_user_id, reply_to_username, message_url,
       media IS NOT NULL, is_content_label, media_type
FROM message_feed_edits;
