-- 005_staff_rules_reports.sql — сотрудники чата, правила чата, жалобы участников.
-- Время — unix epoch (секунды, UTC). Идемпотентна и не зависит от 003/004/006:
-- только CREATE ... IF NOT EXISTS, без ALTER и без ссылок на чужие таблицы.
-- Без FK на chats: это журнал и роли, их не должно стирать удаление чата.

-- Роли привязаны к чату. moderator — ручные санкции, закрепы, карточки жалоб;
-- auditor — только чтение. Администраторы Telegram в таблице не нужны:
-- у них полный доступ всегда.
CREATE TABLE IF NOT EXISTS staff (
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    role       TEXT    NOT NULL CHECK (role IN ('moderator', 'auditor')),
    added_by   INTEGER,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_staff_chat ON staff(chat_id, role);

-- Правила чата: один текст на чат; пустого текста в таблице нет (setrules off удаляет строку).
CREATE TABLE IF NOT EXISTS chat_rules (
    chat_id    INTEGER PRIMARY KEY,
    text       TEXT    NOT NULL CHECK (length(text) > 0),
    updated_by INTEGER,
    updated_at INTEGER NOT NULL
);

-- Жалобы /report. UNIQUE (chat_id, message_id) схлопывает дубли одной жалобы;
-- event_id заполняется после создания карточки проверки в events.
CREATE TABLE IF NOT EXISTS reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    reporter_id INTEGER NOT NULL,
    target_id   INTEGER NOT NULL,
    event_id    INTEGER,
    created_at  INTEGER NOT NULL,
    UNIQUE (chat_id, message_id)
);

-- Кулдаун считается по последней жалобе автора в чате.
CREATE INDEX IF NOT EXISTS idx_reports_reporter
    ON reports(chat_id, reporter_id, created_at DESC);
