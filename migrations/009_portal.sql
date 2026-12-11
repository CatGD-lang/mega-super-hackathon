-- 009_portal.sql — аккаунты сайта, организации, коды подключения, сессии.
-- Время — unix epoch (секунды, UTC). Всё идемпотентно: повторный прогон и
-- старая БД безопасны. Бот и read-write API сайта делят одну data/bot.db.

-- Чаты привязываются к организации автоматически по тому, кто добавил бота.
-- org_id == NULL — чат ещё не привязан ни к одной организации.
ALTER TABLE chats ADD COLUMN org_id INTEGER;
ALTER TABLE chats ADD COLUMN added_by INTEGER;

CREATE INDEX IF NOT EXISTS idx_chats_org ON chats(org_id);
CREATE INDEX IF NOT EXISTS idx_chats_added_by ON chats(added_by);

-- Веб-аккаунт. Идентичность — Telegram user id, который бот присылает в ЛС.
CREATE TABLE IF NOT EXISTS portal_accounts (
    telegram_id   INTEGER PRIMARY KEY,
    password_hash TEXT    NOT NULL,
    created_at    INTEGER NOT NULL
);

-- Организация. Владелец — Telegram-пользователь (до 10 организаций, лимит в коде).
-- Владелец может создать организацию в боте ещё до регистрации аккаунта,
-- поэтому внешнего ключа на portal_accounts здесь нет.
CREATE TABLE IF NOT EXISTS portal_orgs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_telegram_id INTEGER NOT NULL,
    name              TEXT    NOT NULL,
    created_at        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_portal_orgs_owner
    ON portal_orgs(owner_telegram_id);

-- Участники организации и их роли. Пресеты ролей — в коде, кастомные — в portal_roles.
CREATE TABLE IF NOT EXISTS portal_members (
    org_id      INTEGER NOT NULL REFERENCES portal_orgs(id) ON DELETE CASCADE,
    telegram_id INTEGER NOT NULL,
    role_key    TEXT    NOT NULL,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (org_id, telegram_id)
);

-- Кастомные роли, созданные владельцем на сайте: права — JSON-массив строк.
CREATE TABLE IF NOT EXISTS portal_roles (
    org_id     INTEGER NOT NULL REFERENCES portal_orgs(id) ON DELETE CASCADE,
    key        TEXT    NOT NULL,
    name       TEXT    NOT NULL,
    perms      TEXT    NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (org_id, key)
);

-- Одноразовые коды.
--   kind='connect' — 5 минут, выдаётся ботом владельцу для привязки аккаунта;
--   kind='invite'  — вход в чужую панель с ролью role_key (7 дней).
CREATE TABLE IF NOT EXISTS portal_codes (
    code        TEXT    PRIMARY KEY,
    org_id      INTEGER NOT NULL REFERENCES portal_orgs(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL,
    role_key    TEXT    NOT NULL,
    telegram_id INTEGER,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_portal_codes_expires
    ON portal_codes(expires_at);

-- Серверные сессии сайта (cookie `portal_sid`).
CREATE TABLE IF NOT EXISTS portal_sessions (
    token         TEXT    PRIMARY KEY,
    telegram_id   INTEGER NOT NULL,
    active_org_id INTEGER,
    created_at    INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_portal_sessions_account
    ON portal_sessions(telegram_id);
