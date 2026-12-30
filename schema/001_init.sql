-- observable-log SQLite 初始化脚本
-- 目标版本：SQLite 3.34+（支持 FTS5 trigram）；Ubuntu 24.04 自带版本满足要求。

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA auto_vacuum = INCREMENTAL;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS log_offsets (
    service_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    dev INTEGER,
    inode INTEGER,
    offset INTEGER NOT NULL DEFAULT 0,
    last_size INTEGER,
    line_no INTEGER,
    last_read_at INTEGER,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (service_id, file_path)
);

CREATE TABLE IF NOT EXISTS log_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    level TEXT NOT NULL DEFAULT 'UNKNOWN',
    message TEXT NOT NULL,
    raw TEXT NOT NULL,
    trace_id TEXT,
    source_file TEXT,
    line_no INTEGER,
    error_fingerprint TEXT,
    ingested_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_log_service_ts
    ON log_entries (service_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_log_level_ts
    ON log_entries (service_id, level, ts DESC);
CREATE INDEX IF NOT EXISTS idx_log_trace
    ON log_entries (trace_id) WHERE trace_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_log_fingerprint
    ON log_entries (error_fingerprint, ts DESC) WHERE error_fingerprint IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_log_ts
    ON log_entries (ts);

CREATE VIRTUAL TABLE IF NOT EXISTS log_fts USING fts5(
    message,
    raw,
    content = 'log_entries',
    content_rowid = 'id',
    tokenize = 'trigram'
);

CREATE TRIGGER IF NOT EXISTS log_entries_ai
AFTER INSERT ON log_entries
BEGIN
    INSERT INTO log_fts(rowid, message, raw)
    VALUES (new.id, new.message, new.raw);
END;

CREATE TRIGGER IF NOT EXISTS log_entries_ad
AFTER DELETE ON log_entries
BEGIN
    INSERT INTO log_fts(log_fts, rowid, message, raw)
    VALUES ('delete', old.id, old.message, old.raw);
END;

CREATE TRIGGER IF NOT EXISTS log_entries_au
AFTER UPDATE OF message, raw ON log_entries
BEGIN
    INSERT INTO log_fts(log_fts, rowid, message, raw)
    VALUES ('delete', old.id, old.message, old.raw);
    INSERT INTO log_fts(rowid, message, raw)
    VALUES (new.id, new.message, new.raw);
END;

CREATE TABLE IF NOT EXISTS metric_rollup (
    service_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    ts INTEGER NOT NULL,
    avg REAL NOT NULL,
    min REAL NOT NULL,
    max REAL NOT NULL,
    sum REAL NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (service_id, metric, ts)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_metric_ts
    ON metric_rollup (ts);

CREATE TABLE IF NOT EXISTS health_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
    status_code INTEGER,
    latency_ms REAL,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_health_service_ts
    ON health_checks (service_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_health_ts
    ON health_checks (ts);

CREATE TABLE IF NOT EXISTS service_state (
    service_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (status IN ('healthy', 'degraded', 'unhealthy', 'unknown')),
    since INTEGER NOT NULL,
    last_ok_at INTEGER,
    last_error TEXT,
    last_latency_ms REAL,
    version TEXT,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS alert_rule_state (
    rule_id TEXT NOT NULL,
    service_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK (state IN ('pending', 'firing', 'resolved')),
    active_since INTEGER,
    last_fired_at INTEGER,
    last_notified_at INTEGER,
    last_value REAL,
    last_evaluated_at INTEGER,
    alert_event_id INTEGER,
    PRIMARY KEY (rule_id, service_id)
);

CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL,
    service_id TEXT,
    severity TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    status TEXT NOT NULL CHECK (status IN ('firing', 'acknowledged', 'silenced', 'resolved')),
    dedup_key TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    ended_at INTEGER,
    last_evaluated_at INTEGER,
    summary TEXT NOT NULL,
    details_json TEXT,
    ack_by TEXT,
    ack_at INTEGER,
    silenced_until INTEGER,
    notified_at INTEGER
);

CREATE INDEX IF NOT EXISTS idx_alert_status_started
    ON alert_events (status, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_rule_service
    ON alert_events (rule_id, service_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_dedup
    ON alert_events (dedup_key);
CREATE INDEX IF NOT EXISTS idx_alert_started
    ON alert_events (started_at);

CREATE TABLE IF NOT EXISTS deploy_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deploy_id TEXT NOT NULL UNIQUE,
    service_id TEXT NOT NULL,
    version TEXT,
    commit_sha TEXT,
    action TEXT NOT NULL DEFAULT 'deploy',
    status TEXT NOT NULL,
    started_at INTEGER,
    ended_at INTEGER,
    operator TEXT,
    url TEXT,
    payload_json TEXT,
    received_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deploy_service_started
    ON deploy_events (service_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_deploy_started
    ON deploy_events (started_at);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1)),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    ip TEXT,
    user_agent TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_user
    ON sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires
    ON sessions (expires_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    user_id INTEGER,
    username TEXT,
    action TEXT NOT NULL,
    target TEXT,
    ip TEXT,
    result TEXT,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts
    ON audit_logs (ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_user_ts
    ON audit_logs (username, ts DESC);

CREATE TABLE IF NOT EXISTS platform_state (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at INTEGER NOT NULL
);