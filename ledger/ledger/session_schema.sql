CREATE TABLE IF NOT EXISTS task_sessions (
  id                     TEXT PRIMARY KEY,
  task_id                TEXT NOT NULL REFERENCES tasks(task_id),
  session_id             TEXT CHECK (session_id IS NULL OR length(trim(session_id)) > 0),
  alt_session_ids        TEXT,  -- SESSION-ANNOT 双视图归一：native 桥视图 id（JSON 数组）
  generation             INTEGER NOT NULL CHECK (generation > 0),
  state                  TEXT NOT NULL CHECK (state IN
    ('ALLOCATING','ACTIVE','SUSPECT','UNKNOWN','QUARANTINED','TERMINATING','RELEASED')),
  backend                TEXT NOT NULL CHECK (length(trim(backend)) > 0),
  host_id                TEXT NOT NULL CHECK (length(trim(host_id)) > 0),
  idempotency_key        TEXT NOT NULL UNIQUE
    CHECK (idempotency_key = task_id || ':' || generation),
  create_reason_code     TEXT NOT NULL CHECK (create_reason_code IN
    ('FIRST_SESSION','PREVIOUS_NO_ROLLOUT','PREVIOUS_CORRUPT','PREVIOUS_NOT_FOUND',
     'ROUTE_ROTATION','WORKSPACE_ROTATION','OWNER_RESET','SESSION_SCHEMA_MIGRATION',
     'LEGACY_MIGRATION')),
  create_evidence_json   TEXT NOT NULL,
  resolved_target_json   TEXT NOT NULL,
  target_fingerprint     TEXT NOT NULL,
  request_hash           TEXT NOT NULL,
  workspace_id           TEXT,
  workspace_path         TEXT,
  created_for_attempt_id TEXT REFERENCES attempts(attempt_id),
  create_dispatch_id     TEXT,
  create_started_at      TEXT,
  create_request_json    TEXT,
  create_owner           TEXT,
  create_fencing_token   INTEGER NOT NULL DEFAULT 0,
  create_lease_until     TEXT,
  version                INTEGER NOT NULL DEFAULT 0,
  terminal_reason_code   TEXT,
  released_at            TEXT,
  last_seen_at           TEXT,
  last_progress_at       TEXT,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  UNIQUE (task_id, generation),
  CHECK (state != 'ACTIVE' OR session_id IS NOT NULL),
  CHECK (state != 'RELEASED' OR
    (released_at IS NOT NULL AND terminal_reason_code IS NOT NULL
     AND length(trim(terminal_reason_code)) > 0))
);
