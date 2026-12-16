-- Keep the Telegram uniqueness contract while moving VK dedup to its timed,
-- organization-scoped report transaction. Recover VK snapshots only from an
-- exact historical event: the chat's current organization is not provenance.
CREATE TABLE reports_029 (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    reporter_id INTEGER NOT NULL,
    target_id   INTEGER NOT NULL,
    event_id    INTEGER,
    created_at  INTEGER NOT NULL,
    platform    TEXT NOT NULL DEFAULT 'telegram'
        CHECK (platform IN ('telegram', 'vk')
            AND (platform = 'vk') = (chat_id BETWEEN -9007199254740991 AND -4503599627370496)),
    org_id      INTEGER CHECK (org_id IS NULL OR (platform = 'vk' AND org_id > 0))
);

INSERT INTO reports_029(id, chat_id, message_id, reporter_id, target_id,
                        event_id, created_at, platform, org_id)
SELECT r.id, r.chat_id, r.message_id, r.reporter_id, r.target_id,
       r.event_id, r.created_at, r.platform, e.org_id
FROM reports r
LEFT JOIN events e ON r.platform = 'vk' AND e.platform = r.platform AND e.id = r.event_id
    AND e.chat_id = r.chat_id AND e.message_id = r.message_id AND e.user_id = r.target_id;

INSERT INTO sqlite_sequence(name, seq)
SELECT 'reports_029', seq FROM sqlite_sequence WHERE name = 'reports'
    AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'reports_029');
UPDATE sqlite_sequence SET seq = MAX(seq, COALESCE(
    (SELECT seq FROM sqlite_sequence WHERE name = 'reports'), seq
)) WHERE name = 'reports_029';

DROP TABLE reports;
ALTER TABLE reports_029 RENAME TO reports;

CREATE UNIQUE INDEX idx_reports_telegram_message ON reports(chat_id, message_id)
    WHERE platform = 'telegram';
CREATE INDEX idx_reports_reporter ON reports(platform, chat_id, reporter_id, created_at DESC);
CREATE INDEX idx_reports_vk_scope ON reports(chat_id, org_id, reporter_id, created_at DESC)
    WHERE platform = 'vk';
