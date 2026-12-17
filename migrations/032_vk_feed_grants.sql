ALTER TABLE vk_poll_cursor ADD COLUMN last_live_poll_at REAL;

CREATE TABLE vk_feed_grants (
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    chat_id INTEGER NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
    org_id INTEGER NOT NULL REFERENCES portal_orgs(id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL CHECK (epoch > 0),
    checked_at REAL NOT NULL,
    admin INTEGER NOT NULL CHECK (admin IN (0, 1)),
    delete_for_all INTEGER NOT NULL CHECK (delete_for_all IN (0, 1) AND delete_for_all <= admin),
    pin INTEGER NOT NULL CHECK (pin IN (0, 1) AND pin <= admin),
    PRIMARY KEY (bot_id, chat_id)
);
CREATE INDEX idx_vk_feed_grants_org ON vk_feed_grants(org_id, bot_id, chat_id);

CREATE TRIGGER vk_feed_grants_chat_changed
AFTER UPDATE OF org_id, bot_id, native_peer_id, peer_kind, enabled ON chats
WHEN OLD.org_id IS NOT NEW.org_id OR OLD.bot_id IS NOT NEW.bot_id
  OR OLD.native_peer_id IS NOT NEW.native_peer_id OR OLD.peer_kind IS NOT NEW.peer_kind
  OR OLD.enabled IS NOT NEW.enabled
BEGIN
    DELETE FROM vk_feed_grants WHERE bot_id = OLD.bot_id AND chat_id = OLD.chat_id;
END;

CREATE TRIGGER vk_feed_grants_feed_removed
AFTER DELETE ON message_feed_groups WHEN OLD.platform = 'vk'
BEGIN
    DELETE FROM vk_feed_grants WHERE chat_id = OLD.chat_id;
END;
