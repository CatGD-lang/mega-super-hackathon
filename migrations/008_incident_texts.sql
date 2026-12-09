-- 008_incident_texts.sql — тексты флаговых инцидентов для /case.
-- Время — unix epoch (секунды, UTC). Всё идемпотентно (IF NOT EXISTS): повторный
-- прогон и старая БД безопасны. Существующие таблицы не меняются.
-- Храним текст только у событий review/block со сработавшими правилами;
-- чистые сообщения сюда не попадают никогда. Текст обрезан до 2000 символов,
-- просроченные записи (по умолчанию старше 30 дней) удаляются при обращении.
CREATE TABLE IF NOT EXISTS incident_texts (
    event_id   INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    chat_id    INTEGER NOT NULL,
    text       TEXT    NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_incident_texts_created
    ON incident_texts(created_at);

-- Очередь /queue: открытые случаи ручной проверки чата, новые сверху.
CREATE INDEX IF NOT EXISTS idx_events_review_open
    ON events(chat_id, id DESC)
    WHERE verdict = 'review';
