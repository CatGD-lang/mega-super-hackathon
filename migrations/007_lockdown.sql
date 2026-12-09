-- 007_lockdown.sql — закрытие чата (/ro) и режим атаки (/kickall).
-- Время — unix epoch (секунды, UTC). Только CREATE ... IF NOT EXISTS: идемпотентна,
-- не зависит от 003-006, применима к старой БД (001+002). Без FK на chats.
--
-- kind = 'ro'   чат закрыт: permissions_json — права чата ДО закрытия (ChatPermissions
--               как JSON), по ним /rooff возвращает всё как было; until NULL — без срока.
-- kind = 'raid' режим атаки: новых участников исключают до until; kicked — счётчик.
-- Запись живёт, пока режим включён: после перезапуска бота состояние не теряется.

CREATE TABLE IF NOT EXISTS lockdowns (
    chat_id          INTEGER NOT NULL,
    kind             TEXT    NOT NULL CHECK (kind IN ('ro', 'raid')),
    until            INTEGER,
    permissions_json TEXT,
    kicked           INTEGER NOT NULL DEFAULT 0,
    created_by       INTEGER,
    created_at       INTEGER NOT NULL,
    PRIMARY KEY (chat_id, kind)
);

CREATE INDEX IF NOT EXISTS idx_lockdowns_until ON lockdowns(until);
