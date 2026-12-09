-- 002_pending_deletes.sql — отложенные удаления служебных сообщений бота.
-- Нужны, чтобы авто-удаление уведомлений (NOTICE_TTL) переживало перезапуск.
-- Время — unix epoch (секунды, UTC). Без FK на chats: запись временная.

CREATE TABLE IF NOT EXISTS pending_deletes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    delete_at  INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_pending_deletes_delete_at
    ON pending_deletes(delete_at);
