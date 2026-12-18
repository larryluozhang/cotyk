-- Task Ledger E2.1 schema（SPEC.md §2；四轮评审冻结）
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tasks (
  task_id        TEXT PRIMARY KEY,
  title          TEXT NOT NULL,
  contract       TEXT NOT NULL,              -- 合同原文（冻结后不可变）
  contract_hash  TEXT NOT NULL,
  plan_revision  INTEGER NOT NULL DEFAULT 1,
  status         TEXT NOT NULL DEFAULT 'draft' CHECK (status IN
    ('draft','pending','dispatched','running','reviewing','changes_requested',
     'awaiting_merge','merged','cancel_requested','cancelled','blocked',
     'failed','superseded')),
  priority       INTEGER NOT NULL DEFAULT 100,
  required_approvals INTEGER NOT NULL DEFAULT 1,
  cancel_reason  TEXT,
  blocked_reason TEXT,
  version        INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);

-- IDEA-CORE-01：语境锚（context_anchor JSON 为权威，其余为路由热列）。
-- 注意：status CHECK 与 ideas.py 的重建迁移保持同一份列表，禁止漂移。
CREATE TABLE IF NOT EXISTS ideas (
  id              TEXT PRIMARY KEY,
  content         TEXT NOT NULL,
  source          TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'inbox' CHECK (status IN
    ('inbox','triaged','discussing','planned','rejected')),
  linked_task_id  TEXT REFERENCES tasks(task_id),
  note            TEXT,
  context_anchor            TEXT,   -- JSON：project_id/repo_ids/conversation_lineage_id/origin_refs/knowledge_refs
  anchor_version            INTEGER NOT NULL DEFAULT 0,
  active_discussion_id      TEXT,
  discussion_session_id     TEXT,
  latest_context_package_id TEXT,
  latest_dossier_artifact_id TEXT,
  linked_plan_id            TEXT
);

CREATE INDEX IF NOT EXISTS idx_ideas_status_created
  ON ideas(status, created_at);

CREATE TABLE IF NOT EXISTS task_dependencies (
  task_id            TEXT NOT NULL,
  depends_on_task_id TEXT NOT NULL,
  plan_revision      INTEGER NOT NULL,
  dependency_type    TEXT NOT NULL DEFAULT 'required',
  on_failure         TEXT NOT NULL DEFAULT 'block',
  created_at         TEXT NOT NULL,
  PRIMARY KEY (task_id, depends_on_task_id, plan_revision),
  CHECK (task_id != depends_on_task_id)
);

CREATE TABLE IF NOT EXISTS attempts (
  attempt_id           TEXT PRIMARY KEY,
  task_id              TEXT NOT NULL REFERENCES tasks(task_id),
  attempt_no           INTEGER NOT NULL,
  supersedes_attempt_id TEXT,
  -- allocator-harden-02：stale 终态不可逆，抢救一律新建 recovery attempt。
  -- parent_attempt_id 指向被抢救的 stale attempt（审计链）；recovery_reason
  -- 记抢救原因码（STALE_DELIVERY_FOUND/STALE_REEXECUTE）。
  parent_attempt_id    TEXT,
  recovery_reason      TEXT NOT NULL DEFAULT '',
  backend              TEXT,
  session_key          TEXT,
  workspace_id         TEXT,
  host_id              TEXT,
  contract_hash        TEXT NOT NULL,        -- 创建时冻结
  dependency_snapshot  TEXT NOT NULL,        -- JSON 冻结快照
  dispatch_id          TEXT UNIQUE,          -- 派单幂等键
  -- 交付幂等（任务书 #3）：一次逻辑派发固定 delivery_id，首次交付生成后
  -- 终身复用（重试/续跑/nudge 同 id 重发）。桥侧不支持持久化幂等时不得
  -- 假设 exactly-once——重复执行由 G0/G1/G2 门禁与 validations 幂等键挡。
  delivery_id          TEXT NOT NULL DEFAULT '',
  session_binding_id   TEXT REFERENCES task_sessions(id),
  status               TEXT NOT NULL DEFAULT 'created' CHECK (status IN
    ('created','launching','running','suspected','lost','completed','failed',
     'cancel_requested','cancelled','cancelled_with_recovery_required','stale')),
  version              INTEGER NOT NULL DEFAULT 0,
  lease_until          TEXT,                 -- 心跳租约（非进展证明）
  deadline_at          TEXT,                 -- 硬截止
  -- R4 三态分流判定依据（禁用 updated_at 兼任：任何触碰都刷新它，无法表达
  -- "交付请求是否确已发出"的语义；2026-11-24 ac2d0474 launching 僵尸数小时实证）。
  -- launch_started_at：attempt 进入 launching（会话确认创建）的时刻；
  -- delivery_submitted_at：turn 交付请求成功发出（send_prompt 无异常返回）的时刻。
  launch_started_at    TEXT,
  delivery_submitted_at TEXT,
  -- P2 Recovery Controller 等待四分类（recovery_controller.migrate_up 同款补列）：
  -- WAIT_MACHINE 机器等待宽限不催 / WAIT_HUMAN 人工等待不催进 inbox /
  -- WAIT_EXTERNAL 外部等待重试预算 / YIELDED 主动让出可接管 / UNKNOWN 有限诊断
  wait_kind            TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (wait_kind IN
    ('WAIT_MACHINE','WAIT_HUMAN','WAIT_EXTERNAL','YIELDED','UNKNOWN')),
  exit_reason          TEXT,
  head_sha             TEXT,
  pid                  INTEGER,
  process_start_time   TEXT,
  started_at           TEXT,
  finished_at          TEXT,
  -- P3 Attempt 生命周期状态机升级：新生命周期视图列 + 结构化进度列
  -- （Devin 式，外部可查，不靠最终自然语言回复判断进展）。
  lifecycle_state      TEXT NOT NULL DEFAULT 'RUNNABLE',
  current_task         TEXT NOT NULL DEFAULT '',
  completed_tasks      TEXT NOT NULL DEFAULT '[]',
  next_task            TEXT NOT NULL DEFAULT '',
  waiting_for          TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL,
  UNIQUE (task_id, attempt_no)
);

CREATE TABLE IF NOT EXISTS validations (
  validation_id     TEXT PRIMARY KEY,
  validation_run_id TEXT NOT NULL,
  attempt_id        TEXT NOT NULL REFERENCES attempts(attempt_id),
  workspace_id      TEXT,
  gate              TEXT NOT NULL CHECK (gate IN ('G0','G1','G2','G-test','G-accept','REL-release-assets','REL-endpoint-wiring')),
  status            TEXT NOT NULL CHECK (status IN ('passed','failed','error','stale')),
  subject_sha       TEXT NOT NULL,
  evaluator_type    TEXT NOT NULL,           -- agent/human/script
  evaluator_id      TEXT,
  idempotency_key   TEXT NOT NULL UNIQUE,
  evidence_json     TEXT NOT NULL DEFAULT '{}',
  stale             INTEGER NOT NULL DEFAULT 0,
  started_at        TEXT,
  completed_at      TEXT,
  created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
  artifact_id TEXT PRIMARY KEY,
  task_id     TEXT,
  attempt_id  TEXT,
  kind        TEXT NOT NULL,                 -- diff/test_report/review/log
  uri         TEXT NOT NULL,
  sha256      TEXT,
  meta_json   TEXT NOT NULL DEFAULT '{}',
  created_at  TEXT NOT NULL,
  -- IDEA-CORE-01：通用归属 + 版本化不可覆盖（Dossier / Context Package）
  owner_type    TEXT,                        -- idea/task/attempt/plan
  owner_id      TEXT,
  artifact_type TEXT,                        -- idea_dossier/context_package/...
  version       INTEGER,
  content_hash  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_artifacts_owner_version
  ON artifacts(owner_type, owner_id, artifact_type, version)
  WHERE owner_type IS NOT NULL;

-- FIX-19 Dispatch Preflight Gate：结构化合同（Draft→Preflight→sealed）。
-- 自由文本合同经 adapter 转 Draft，验证通过才可 sealed；修改只许走 Revision。
CREATE TABLE IF NOT EXISTS dispatch_contracts (
  contract_id       TEXT PRIMARY KEY,
  task_id           TEXT,
  repo_id           TEXT NOT NULL,             -- repo_root 的稳定短标识（basename@hash8）
  repo_root         TEXT NOT NULL,
  host_id           TEXT NOT NULL,
  bridge_id         TEXT,                      -- host:backend 路由键（runner 桥表内为合法）
  requested_backend TEXT NOT NULL,
  allowed_paths     TEXT NOT NULL DEFAULT '[]',-- JSON
  g0_required_paths TEXT NOT NULL DEFAULT '[]',-- JSON（g0 命令静态提取的候选文件）
  validation_status TEXT NOT NULL DEFAULT 'draft'
                    CHECK (validation_status IN ('draft','valid','invalid')),
  sealed            INTEGER NOT NULL DEFAULT 0,
  revision          INTEGER NOT NULL DEFAULT 1,
  contract_hash     TEXT NOT NULL,
  contract_json     TEXT NOT NULL,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dispatch_contracts_task
  ON dispatch_contracts(task_id, revision);

CREATE TABLE IF NOT EXISTS merge_requests (
  merge_request_id   TEXT PRIMARY KEY,
  task_id            TEXT NOT NULL REFERENCES tasks(task_id),
  attempt_id         TEXT NOT NULL REFERENCES attempts(attempt_id),
  head_sha           TEXT NOT NULL,
  target_branch      TEXT NOT NULL,
  target_base_sha    TEXT NOT NULL,
  contract_hash      TEXT NOT NULL,
  g0_validation_id   TEXT,
  g1_validation_id   TEXT,
  g2_validation_id   TEXT,
  status             TEXT NOT NULL DEFAULT 'open' CHECK (status IN
    ('open','approved','expired','revoked','merge_conflict','merged')),
  approval_token_hash TEXT,
  approval_expires_at TEXT,
  approved_by        TEXT,
  approved_at        TEXT,
  required_approvals INTEGER NOT NULL DEFAULT 1,
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);

-- R2 统一事件版本头：与 events 表同生（新库路径免迁移）
CREATE TABLE IF NOT EXISTS aggregate_heads (
  aggregate_type TEXT NOT NULL,
  aggregate_id   TEXT NOT NULL,
  version        INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (aggregate_type, aggregate_id)
);

CREATE TABLE IF NOT EXISTS events (
  event_id         TEXT PRIMARY KEY,
  aggregate_type   TEXT NOT NULL,            -- task/attempt/validation/merge_request/plan
  aggregate_id     TEXT NOT NULL,
  aggregate_version INTEGER NOT NULL,
  event_type       TEXT NOT NULL,
  actor_type       TEXT NOT NULL,            -- dispatcher/agent/human/system
  actor_id         TEXT,
  idempotency_key  TEXT UNIQUE,
  correlation_id   TEXT,
  causation_id     TEXT,
  schema_version   INTEGER NOT NULL DEFAULT 1,
  occurred_at      TEXT NOT NULL,            -- 事件发生（外部视角）
  recorded_at      TEXT NOT NULL,            -- 入账
  payload_json     TEXT NOT NULL DEFAULT '{}',
  UNIQUE (aggregate_type, aggregate_id, aggregate_version)
);

CREATE INDEX IF NOT EXISTS idx_events_agg ON events(aggregate_type, aggregate_id);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id);
CREATE INDEX IF NOT EXISTS idx_validations_attempt ON validations(attempt_id);

-- CP-AUTH-01：Capability 授权体系（详见 ledger/auth.py；老库走
-- auth.migrate_up 幂等建表，这里同款 DDL 保证新库一次建齐）
CREATE TABLE IF NOT EXISTS capability_grants (
  grant_id             TEXT PRIMARY KEY,
  principal_id         TEXT NOT NULL,
  principal_type       TEXT NOT NULL CHECK (principal_type IN
    ('owner','dispatcher','worker','bridge_host','service')),
  issuer_principal_id  TEXT NOT NULL,
  capability           TEXT NOT NULL,
  resource_scope_json  TEXT NOT NULL DEFAULT '{}',
  constraints_json     TEXT NOT NULL DEFAULT '{}',
  token_hash           TEXT,
  parent_grant_id      TEXT REFERENCES capability_grants(grant_id),
  valid_from           TEXT NOT NULL,
  expires_at           TEXT,
  revoked_at           TEXT,
  created_at           TEXT NOT NULL,
  realm_id             TEXT NOT NULL DEFAULT 'realm-6b1f2a5e-8c4d-4f9e-9a7b-2d3c4e5f6a7b',
  audience             TEXT NOT NULL DEFAULT 'task-ledger',
  authz_epoch          INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS capability_tokens_used (
  jti         TEXT PRIMARY KEY,
  expires_at  TEXT NOT NULL,
  used_at     TEXT NOT NULL
);

-- RC-04（ADR-RECOVERY-v1 §4）：recovery_decisions 查询投影。
-- 事实源是 events（14 个 RECOVERY_* 事件类型，aggregate_type=recovery_decision）；
-- 本表是投影，与事件同事务写入（ledger/recovery_decisions.py），可由
-- rebuild_projection 从 events 回放自愈。幂等键=task+attempt+failure_event。
CREATE TABLE IF NOT EXISTS recovery_decisions (
  decision_id      TEXT PRIMARY KEY,
  task_id          TEXT NOT NULL,
  attempt_id       TEXT,
  task_version     INTEGER NOT NULL,
  trigger_source   TEXT NOT NULL,
  idempotency_key  TEXT NOT NULL UNIQUE,
  evidence_sha256  TEXT,
  evidence_json    TEXT,
  diagnosis_json   TEXT,
  -- RC-09：proposed/approved 不做 DB CHECK 枚举收口——§6 要求任何 merge
  -- 类提案都能落账并被 Policy Gate deny（含执行层双闸拦截），DB 层拒收
  -- 会让直合提案无处落账；枚举校验由 record_proposal/record_human_approval
  -- 的写入路径与 Policy Gate 裁决承担。
  proposed_action  TEXT,
  risk             TEXT,
  confidence_json  TEXT,
  approved_action  TEXT,
  approval_type    TEXT,
  model_id         TEXT,
  prompt_version   TEXT,
  -- RC-13：LLM advisory 行标记；与 approved/executed 三元分离。
  decision         TEXT NOT NULL DEFAULT 'recovery_action',
  policy_version   TEXT,
  status           TEXT NOT NULL DEFAULT 'CREATED' CHECK (status IN
    ('CREATED','EVIDENCE_READY','PENDING','PROPOSED','POLICY_REJECTED',
     'AWAITING_HUMAN','APPROVED','HUMAN_REJECTED','EXECUTING','EXECUTED',
     'EXECUTION_FAILED','CANCELLED')),
  mode             TEXT NOT NULL DEFAULT 'shadow' CHECK (mode IN
    ('shadow','assisted','auto')),
  execution_result TEXT,
  schema_version   INTEGER NOT NULL DEFAULT 1,
  correlation_id   TEXT,
  causation_id     TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_decisions_task
  ON recovery_decisions(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_recovery_decisions_status
  ON recovery_decisions(status);
-- RC-03：证据 artifact 不可变；新证据只能追加新 artifact。
CREATE TRIGGER IF NOT EXISTS recovery_evidence_artifact_no_update
BEFORE UPDATE OF task_id, attempt_id, kind, uri, sha256, meta_json, owner_type,
  owner_id, artifact_type, version, content_hash, created_at ON artifacts
WHEN OLD.artifact_type='recovery_evidence_snapshot'
BEGIN SELECT RAISE(ABORT, 'recovery evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS recovery_evidence_artifact_no_delete
BEFORE DELETE ON artifacts
WHEN OLD.artifact_type='recovery_evidence_snapshot'
BEGIN SELECT RAISE(ABORT, 'recovery evidence is immutable'); END;
-- RC-07a 验收器 LLM 显式配置（运行时由 ledger.verifier_config.MIGRATE_SQL 幂等建表）
CREATE TABLE IF NOT EXISTS verifier_llm_config (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  realm_id           TEXT NOT NULL DEFAULT 'default',
  scope              TEXT NOT NULL CHECK (scope IN ('global','gate','tier')),
  gate               TEXT,
  risk_tier          TEXT CHECK (risk_tier IS NULL OR risk_tier IN ('low','high')),
  model_id           TEXT NOT NULL,
  gateway_url        TEXT,
  concurrency_limit  INTEGER,
  timeout_s          INTEGER,
  per_call_budget_usd REAL,
  daily_budget_usd   REAL,
  version            INTEGER NOT NULL,
  updated_by         TEXT,
  updated_at         TEXT NOT NULL,
  UNIQUE (realm_id, scope, gate, risk_tier, version)
);
CREATE INDEX IF NOT EXISTS idx_verifier_cfg_lookup
  ON verifier_llm_config (realm_id, scope, gate, risk_tier, version);

-- P3 Attempt 生命周期旁路列自愈触发器（backlog/p3-attempt-statemachine）：
-- 任何写路径直改 attempts.status（bind_attempt / plan_ops / migrate_session_
-- bindings / core._transition 等）都会触发本触发器，用 NEW.status + NEW.wait_kind
-- 重算 lifecycle_state，保证持久化投影列与读端实时投影一致，对账零漂移。
-- wait_kind 细分仅对 running 生效；wait_kind 单独变化由 set_wait_kind 显式重算。
CREATE TRIGGER IF NOT EXISTS attempts_lifecycle_state_sync
AFTER UPDATE OF status ON attempts
FOR EACH ROW
WHEN NEW.lifecycle_state IS NOT
     (CASE
        WHEN NEW.status IN ('created','launching') THEN 'RUNNABLE'
        WHEN NEW.status='running' AND NEW.wait_kind='WAIT_MACHINE' THEN 'WAITING_MACHINE'
        WHEN NEW.status='running' AND NEW.wait_kind='WAIT_HUMAN' THEN 'WAITING_HUMAN'
        WHEN NEW.status='running' AND NEW.wait_kind='WAIT_EXTERNAL' THEN 'WAITING_EXTERNAL'
        WHEN NEW.status='running' THEN 'AGENT_RUNNING'
        WHEN NEW.status IN ('suspected','lost','cancelled_with_recovery_required')
          THEN 'RECOVERY_PENDING'
        WHEN NEW.status='completed' THEN 'COMPLETED'
        WHEN NEW.status IN ('failed','stale') THEN 'FAILED'
        WHEN NEW.status IN ('cancel_requested','cancelled') THEN 'CANCELLED'
        ELSE 'RUNNABLE'
      END)
BEGIN
  UPDATE attempts SET lifecycle_state = CASE
    WHEN NEW.status IN ('created','launching') THEN 'RUNNABLE'
    WHEN NEW.status='running' AND NEW.wait_kind='WAIT_MACHINE' THEN 'WAITING_MACHINE'
    WHEN NEW.status='running' AND NEW.wait_kind='WAIT_HUMAN' THEN 'WAITING_HUMAN'
    WHEN NEW.status='running' AND NEW.wait_kind='WAIT_EXTERNAL' THEN 'WAITING_EXTERNAL'
    WHEN NEW.status='running' THEN 'AGENT_RUNNING'
    WHEN NEW.status IN ('suspected','lost','cancelled_with_recovery_required')
      THEN 'RECOVERY_PENDING'
    WHEN NEW.status='completed' THEN 'COMPLETED'
    WHEN NEW.status IN ('failed','stale') THEN 'FAILED'
    WHEN NEW.status IN ('cancel_requested','cancelled') THEN 'CANCELLED'
    ELSE 'RUNNABLE'
  END WHERE attempt_id=NEW.attempt_id;
END;
