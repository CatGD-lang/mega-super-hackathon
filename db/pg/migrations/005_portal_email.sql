-- 005_portal_email: email аккаунта сайта как второй идентификатор входа.
--
-- Nullable on purpose: accounts created before the email slice stay NULL and
-- log in by Telegram ID. New registrations always write the canonical form
-- (trim + lower case) — enforced by app/services/portal.py. Metadata-only on
-- PG 11+: no DEFAULT, no NOT NULL, no CHECK, so neither the table nor its
-- indexes are rewritten.
--
-- Prefix limitation (explicit): another branch carries a deferred durable
-- update-inbox migration that also claims the 005 number in this repo
-- (005_update_inbox.sql, untracked yet) and main also has
-- 004_stats_daily_org_scope. Applying 005 to a database whose ledger already
-- holds 001-003 but not 004 would record a non-prefix history
-- (schema,001,002,003,005) and the next runner call raises HistoryError until
-- 004 is applied. Both 005 files are additive and touch disjoint objects
-- (portal_accounts here, update_inbox there), so SQL-wise they do not conflict;
-- but two different files cannot both be registered as version "005" in the
-- same ledger (duplicate version in the registry). Intermediate PG
-- environments therefore must take 005 together with 004 and rename the
-- inbox migration to 006 on integration; the prefix guard itself is not
-- weakened.
ALTER TABLE portal_accounts ADD COLUMN IF NOT EXISTS email TEXT;

-- Unique email. PostgreSQL allows many NULLs, so a plain unique index is
-- enough for legacy accounts; lower(email) keeps rows written outside the
-- service from colliding by case.
CREATE UNIQUE INDEX IF NOT EXISTS idx_portal_accounts_email ON portal_accounts (lower(email));
