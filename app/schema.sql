CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT
);

CREATE TABLE IF NOT EXISTS groups (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    username TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    display_name TEXT,
    first_seen_at TEXT NOT NULL,
    joined_at TEXT NOT NULL,
    last_seen_at TEXT,
    message_count INTEGER NOT NULL DEFAULT 0,
    strikes INTEGER NOT NULL DEFAULT 0,
    last_strike_at TEXT,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS whitelist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    user_id INTEGER NOT NULL,
    username TEXT,
    reason TEXT NOT NULL DEFAULT '',
    added_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_whitelist_user ON whitelist(user_id);
CREATE INDEX IF NOT EXISTS idx_whitelist_expiry ON whitelist(expires_at);

CREATE TABLE IF NOT EXISTS account_pool (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    display_name TEXT,
    strikes INTEGER NOT NULL DEFAULT 0,
    sample_count INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT,
    cleared_until TEXT,
    last_reason TEXT NOT NULL DEFAULT '',
    last_category TEXT NOT NULL DEFAULT 'other',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_pool_expiry ON account_pool(expires_at);

CREATE TABLE IF NOT EXISTS moderation_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    chat_title TEXT,
    message_id INTEGER,
    user_id INTEGER NOT NULL,
    username TEXT,
    display_name TEXT,
    actor_type TEXT NOT NULL DEFAULT 'user',
    sender_chat_id INTEGER,
    sender_chat_title TEXT,
    forward_origin TEXT,
    source TEXT NOT NULL,
    original_text TEXT NOT NULL DEFAULT '',
    normalized_text TEXT NOT NULL DEFAULT '',
    is_ad INTEGER NOT NULL,
    score REAL,
    threshold REAL,
    category TEXT NOT NULL DEFAULT 'other',
    reason TEXT NOT NULL DEFAULT '',
    model TEXT,
    cached INTEGER NOT NULL DEFAULT 0,
    prefilter_reason TEXT,
    media_type TEXT,
    media_file_id TEXT,
    media_file_unique_id TEXT,
    punishment TEXT NOT NULL DEFAULT 'delete_only',
    delete_ok INTEGER NOT NULL DEFAULT 0,
    delete_error TEXT,
    punishment_ok INTEGER NOT NULL DEFAULT 0,
    punishment_error TEXT,
    strike_applied INTEGER NOT NULL DEFAULT 0,
    restored_at TEXT,
    restored_by TEXT,
    restored_message_id INTEGER,
    feedback_recorded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_logs_created ON moderation_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_logs_chat_created ON moderation_logs(chat_id, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_user ON moderation_logs(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_message ON moderation_logs(chat_id, message_id);
CREATE INDEX IF NOT EXISTS idx_logs_restored ON moderation_logs(restored_at);

CREATE TABLE IF NOT EXISTS ad_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    log_id INTEGER NOT NULL,
    chat_id INTEGER,
    chat_title TEXT,
    text_excerpt TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other',
    score REAL,
    is_false_positive INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_samples_user ON ad_samples(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_samples_log ON ad_samples(log_id);

CREATE TABLE IF NOT EXISTS feedback_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    log_id INTEGER UNIQUE,
    chat_id INTEGER,
    user_id INTEGER,
    text TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_chat ON feedback_samples(chat_id, created_at);

CREATE TABLE IF NOT EXISTS ai_cache (
    cache_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    model TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cache_expiry ON ai_cache(expires_at);

CREATE TABLE IF NOT EXISTS metrics_daily (
    day TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    total_messages INTEGER NOT NULL DEFAULT 0,
    prefilter_skipped INTEGER NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0,
    cache_hits INTEGER NOT NULL DEFAULT 0,
    ai_failures INTEGER NOT NULL DEFAULT 0,
    ads_detected INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    banned INTEGER NOT NULL DEFAULT 0,
    pool_restricted INTEGER NOT NULL DEFAULT 0,
    restored INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, chat_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    details TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at);

-- 同一消息/日志的并发处理认领。TTL 到期后可被其他处理器接管，避免崩溃后永久卡住。
CREATE TABLE IF NOT EXISTS message_claims (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    token TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_message_claims_claimed ON message_claims(claimed_at);

CREATE TABLE IF NOT EXISTS restore_claims (
    log_id INTEGER PRIMARY KEY,
    token TEXT NOT NULL,
    actor TEXT NOT NULL,
    claimed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_restore_claims_claimed ON restore_claims(claimed_at);
