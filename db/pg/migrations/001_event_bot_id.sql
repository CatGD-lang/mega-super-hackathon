-- Provenance of the bot that handled an event (the site-delete slice must call
-- exactly that bot). events is the single source for the command: a chat may
-- have several bots or change one, so chats.bot_id is deliberately not added.
--
-- Nullable on purpose: historical rows have no provenance and stay NULL (no
-- backfill). Metadata-only on PG 11+: no DEFAULT, no NOT NULL and no CHECK, so
-- old partitions are neither rewritten nor scanned. Positivity is enforced by
-- the application when it writes the value. No index yet: site-delete resolves
-- one event by its exact identity (created_at, id).
ALTER TABLE events ADD COLUMN IF NOT EXISTS bot_id BIGINT;
