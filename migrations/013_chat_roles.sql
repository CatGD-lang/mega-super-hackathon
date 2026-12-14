-- 013_chat_roles.sql -- index of Telegram chat participant roles (owner/admin).
--
-- This table is deliberately independent of `staff` (moderator/auditor) and of
-- `portal_roles` (organization roles). Those are roles the bot's operators grant;
-- this one mirrors what Telegram itself reports for the chat member. They must
-- never be confused: a portal owner is not a chat admin, and a chat admin is not
-- a staff member.
--
-- `status` is the Telegram ChatMemberStatus value as plain text
-- (`creator`, `administrator`, `member`, `left`, `kicked`, `restricted`).
-- `is_admin` is 1 only for `creator`/`administrator`; it is stored explicitly so
-- the hot path reads one column and never has to interpret text.
-- `checked_at` is the unix epoch (seconds) of the last authoritative answer from
-- Telegram. Entries older than the TTL are re-checked before they are trusted.
CREATE TABLE IF NOT EXISTS chat_roles (
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    status     TEXT    NOT NULL,
    is_admin   INTEGER NOT NULL CHECK (is_admin IN (0, 1)),
    checked_at INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
