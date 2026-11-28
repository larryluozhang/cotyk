CREATE TABLE IF NOT EXISTS session_scheduler_leases (
  scope           TEXT PRIMARY KEY,
  scheduler_id    TEXT NOT NULL,
  leader_epoch    INTEGER NOT NULL CHECK (leader_epoch > 0),
  lease_until     TEXT NOT NULL,
  heartbeat_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_turns (
  idempotency_key TEXT PRIMARY KEY,
  binding_id      TEXT NOT NULL REFERENCES task_sessions(id),
  attempt_id      TEXT NOT NULL REFERENCES attempts(attempt_id),
  -- 交付幂等：一次逻辑派发固定 delivery_id，重试复用同一 id（attempt 首次交付
  -- 后不变）。桥侧持久化幂等支持不可假设 exactly-once——worker 可能重复执行，
  -- 重复交付由 G0/G1/G2 门禁与 validations 幂等键挡，delivery_id 只保证
  -- 请求层不重放（同 id 重发被桥/turn 幂等键吸收）。
  delivery_id     TEXT NOT NULL DEFAULT '',
  turn_sequence   INTEGER NOT NULL CHECK (turn_sequence > 0),
  request_hash    TEXT NOT NULL,
  -- ABANDONED（allocator-harden-02 R1）：attempt 落终态（stale/failed/cancelled）
  -- 时其未确认 turn 由同事务清扫为 ABANDONED——不是 COMPLETED（严禁伪造完成，
  -- UNKNOWN 保留对账能力，先对账后处置）。ABANDONED turn 不再占执行槽。
  state           TEXT NOT NULL CHECK (state IN ('REQUESTED','SUBMITTED','UNKNOWN','COMPLETED','ABANDONED')),
  fencing_token   INTEGER NOT NULL,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (binding_id, attempt_id, turn_sequence)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_binding_active_turn
ON session_turns(binding_id) WHERE state IN ('REQUESTED','SUBMITTED','UNKNOWN');
