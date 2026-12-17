CREATE TABLE portal_identity_links (
    platform TEXT NOT NULL CHECK (platform IN ('telegram', 'vk')),
    user_id INTEGER NOT NULL CHECK (user_id > 0 AND (platform <> 'vk' OR user_id < 2000000000)),
    account_platform TEXT NOT NULL CHECK (account_platform <> platform),
    account_id INTEGER NOT NULL,
    linked_at INTEGER NOT NULL,
    PRIMARY KEY (platform, user_id),
    UNIQUE (account_platform, account_id),
    FOREIGN KEY (account_platform, account_id) REFERENCES portal_accounts(platform, telegram_id)
        ON DELETE CASCADE
);

CREATE TABLE portal_identity_codes (
    platform TEXT NOT NULL CHECK (platform IN ('telegram', 'vk')),
    user_id INTEGER NOT NULL CHECK (user_id > 0 AND (platform <> 'vk' OR user_id < 2000000000)),
    digest TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (platform, user_id)
);
CREATE INDEX idx_portal_identity_codes_expires ON portal_identity_codes(expires_at);

-- Registration and alias linking are separate entry points, but the ID is reserved by either.
CREATE TRIGGER portal_identity_link_unregistered BEFORE INSERT ON portal_identity_links
WHEN EXISTS (SELECT 1 FROM portal_accounts
             WHERE platform = NEW.platform AND telegram_id = NEW.user_id)
BEGIN
    SELECT RAISE(ABORT, 'portal identity already registered');
END;

CREATE TRIGGER portal_account_identity_unlinked BEFORE INSERT ON portal_accounts
WHEN EXISTS (SELECT 1 FROM portal_identity_links
             WHERE platform = NEW.platform AND user_id = NEW.telegram_id)
BEGIN
    SELECT RAISE(ABORT, 'portal identity already linked');
END;
