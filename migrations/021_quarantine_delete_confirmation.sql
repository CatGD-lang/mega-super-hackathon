-- Older events only record the plan; their actual deletion result is unknown.
ALTER TABLE events ADD COLUMN auto_delete_confirmed_at INTEGER;
