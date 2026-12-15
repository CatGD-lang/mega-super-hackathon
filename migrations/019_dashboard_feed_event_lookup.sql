CREATE INDEX idx_events_chat_message_created
ON events(chat_id, message_id, created_at)
WHERE message_id IS NOT NULL;
