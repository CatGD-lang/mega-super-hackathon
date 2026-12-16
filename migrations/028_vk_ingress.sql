CREATE TABLE vk_poll_cursor (
    group_id INTEGER PRIMARY KEY CHECK (group_id > 0),
    epoch INTEGER NOT NULL DEFAULT 0,
    lease_expires_at REAL,
    ts TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0,
    gap_reason TEXT CHECK (gap_reason IN ('history_expired', 'server_reset')),
    gap_from_ts TEXT,
    gap_to_ts TEXT,
    gap_revision INTEGER,
    last_ingest_seq INTEGER NOT NULL DEFAULT 0,
    retained_count INTEGER NOT NULL DEFAULT 0 CHECK (retained_count >= 0)
);

CREATE TABLE vk_inbox (
    group_id INTEGER NOT NULL CHECK (group_id > 0),
    delivery_key TEXT NOT NULL,
    ingest_seq INTEGER NOT NULL,
    peer_id INTEGER,
    status TEXT NOT NULL CHECK (status IN ('pending', 'claimed', 'done', 'dead')),
    received_at REAL NOT NULL,
    finished_at REAL,
    kind TEXT,
    payload TEXT,
    diagnostic TEXT CHECK (diagnostic IN ('malformed_update', 'processing_failed')),
    claim_token TEXT,
    claim_expires_at REAL,
    PRIMARY KEY (group_id, delivery_key),
    UNIQUE (group_id, ingest_seq),
    CHECK ((status = 'claimed') = (claim_token IS NOT NULL AND claim_expires_at IS NOT NULL)),
    CHECK ((status IN ('pending', 'claimed')) = (payload IS NOT NULL AND kind IS NOT NULL)),
    CHECK (payload IS NULL OR peer_id IS NOT NULL),
    CHECK ((status IN ('done', 'dead')) = (finished_at IS NOT NULL))
);

CREATE INDEX idx_vk_inbox_queue ON vk_inbox(group_id, status, peer_id, ingest_seq);
CREATE INDEX idx_vk_inbox_head ON vk_inbox(group_id, peer_id, ingest_seq)
    WHERE status IN ('pending', 'claimed');
CREATE INDEX idx_vk_inbox_active_order ON vk_inbox(group_id, ingest_seq)
    WHERE status IN ('pending', 'claimed');
CREATE INDEX idx_vk_inbox_expiry ON vk_inbox(group_id, finished_at)
    WHERE finished_at IS NOT NULL;

CREATE TABLE vk_operations (
    group_id INTEGER NOT NULL CHECK (group_id > 0),
    operation_key TEXT NOT NULL,
    peer_id INTEGER NOT NULL CHECK (peer_id != 0),
    method TEXT NOT NULL,
    intent_hash TEXT NOT NULL,
    params_json TEXT,
    random_id INTEGER CHECK (random_id BETWEEN -2147483648 AND 2147483647 AND random_id != 0),
    status TEXT NOT NULL CHECK (status IN ('queued', 'claimed', 'running',
                                           'succeeded', 'failed', 'unknown')),
    created_at REAL NOT NULL,
    not_before REAL NOT NULL,
    deadline REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
    claim_token TEXT,
    claim_expires_at REAL,
    finished_at REAL,
    PRIMARY KEY (group_id, operation_key),
    CHECK ((method = 'messages.send') = (random_id IS NOT NULL)),
    CHECK ((status IN ('claimed', 'running')) =
           (claim_token IS NOT NULL AND claim_expires_at IS NOT NULL)),
    CHECK ((status IN ('succeeded', 'failed', 'unknown')) = (finished_at IS NOT NULL)),
    CHECK ((status NOT IN ('succeeded', 'failed')) = (params_json IS NOT NULL)),
    CHECK (attempts BETWEEN 0 AND max_attempts)
);

CREATE UNIQUE INDEX idx_vk_operations_random_id ON vk_operations(group_id, peer_id, random_id)
    WHERE random_id IS NOT NULL;
CREATE INDEX idx_vk_operations_ready ON vk_operations(group_id, status, not_before);
CREATE INDEX idx_vk_operations_lease ON vk_operations(group_id, status, claim_expires_at)
    WHERE claim_expires_at IS NOT NULL;
CREATE INDEX idx_vk_operations_deadline ON vk_operations(group_id, status, deadline)
    WHERE status IN ('queued', 'claimed');
CREATE INDEX idx_vk_operations_expiry ON vk_operations(group_id, finished_at)
    WHERE status IN ('succeeded', 'failed');
