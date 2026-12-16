"""Recovery Controller（v1.0 规格书 §1/§2/§9，AUTO-1 Shadow → AUTO-2 接管）。

- 三张新表：failure_records / recovery_actions / circuit_breakers（幂等迁移）；
- AUTO-1 Shadow 旁路：只读现有 events/attempts/validations，对失败 attempt 做
  一级确定性分类，写 failure_records(status='shadow')；
- AUTO-2 接管（execution_enabled，默认开）：quota_exhausted /
  provider_unavailable 两类产出 status='active' 决策并由本模块执行——
  配额墙挂起（task 保持 pending + hold_until=重置窗口，不烧 attempt），
  provider 抖动指数退避+jitter；其余类维持现状（仍走 retry.py）；
- 幂等恢复：recovery_actions 键 recovery:{failure_id}:{action}:{retry_index}，
  调度器崩溃重启不重复执行。
"""
from __future__ import annotations

import json
import os
import random
import uuid
from datetime import datetime, timedelta, timezone

CLASSIFIER_VERSION = "shadow-l0-deterministic-v1"

FAILURE_CLASSES = ("quota_exhausted", "bridge_unavailable", "worker_noncompliance",
                   "validation_failure", "unknown_failure")
PLANES = ("execution", "verification", "integration")

# Shadow 决策映射（仅记录，不执行）
SHADOW_DECISIONS = {
    "quota_exhausted": "suspend_until_reset",
    "provider_unavailable": "backoff_retry",
    "bridge_unavailable": "backoff_retry",
    "worker_noncompliance": "rework_with_feedback",
    "validation_failure": "rework_by_gate_result",
    "dir_drift": "rework_with_feedback",
    "origin_drift": "rework_with_feedback",
    "unknown_failure": "human_intervention",
}

# AUTO-2 接管类：本模块直接执行恢复决策（其余类仍走 retry.py）
ACTIVE_CLASSES = ("quota_exhausted", "provider_unavailable")
# 基础设施故障类：不烧 attempt（规格书 §1：attempt 消耗由执行证据决定）
INFRA_CLASSES = ("quota_exhausted", "provider_unavailable", "bridge_unavailable")
# 合同执行方向错误类：属「方向错」而非能力/瞬态环境故障，不烧 attempt 预算，
# 但保留 reworks 返工上限（防空交付无限循环）。与 INFRA_CLASSES 语义不同——
# 不得并入后者（会误触发 provider 级挂起/退避）。
EXECUTION_DIRECTION_CLASSES = ("dir_drift", "origin_drift")

# 配置（环境变量可覆盖）
QUOTA_HOLD_MIN = float(os.environ.get("RECOVERY_QUOTA_HOLD_MIN", "60"))
BACKOFF_BASE_S = float(os.environ.get("RECOVERY_BACKOFF_BASE_S", "60"))
BACKOFF_MAX_S = float(os.environ.get("RECOVERY_BACKOFF_MAX_S", "3600"))


def backoff_delay(retry_index: int, *, base: float = BACKOFF_BASE_S,
                  maximum: float = BACKOFF_MAX_S,
                  jitter=random.uniform) -> float:
    """指数退避 + ±20% jitter（可注入 rng 供测试）。"""
    delay = min(base * (2 ** retry_index), maximum)
    return delay * jitter(0.8, 1.2)

# retry.py 实际决策的观测映射（从 task 状态迁移推断）
ACTUAL_DECISIONS = {
    "pending": "backoff_retry",            # failed→pending：自动重派
    "dispatched": "rework_with_feedback",  # changes_requested→dispatched：返工
    "blocked": "human_intervention",       # attempts/reworks 耗尽
}

DDL_FAILURE_RECORDS = """
CREATE TABLE IF NOT EXISTS failure_records (
  failure_id         TEXT PRIMARY KEY,
  event_id           TEXT UNIQUE,           -- 触发的 attempt.failed 事件（幂等）
  attempt_id         TEXT,
  task_id            TEXT,
  plane              TEXT NOT NULL CHECK (plane IN ('execution','verification','integration')),
  failure_class      TEXT NOT NULL CHECK (failure_class IN
    ('quota_exhausted','provider_unavailable','bridge_unavailable','worker_crash',
     'worker_timeout','worker_noncompliance','partial_delivery','validation_failure',
     'validator_failure','repository_failure','integration_conflict','policy_violation',
     'dir_drift','origin_drift','unknown_failure')),
  confidence         REAL NOT NULL DEFAULT 0.0,
  predicted_class    TEXT,
  final_class        TEXT,                  -- 人工纠偏后回填（离线）
  classifier_version TEXT NOT NULL,
  evidence_json      TEXT NOT NULL DEFAULT '{}',
  status             TEXT NOT NULL DEFAULT 'shadow' CHECK (status IN
    ('shadow','active','resolved','discarded')),
  detected_at        TEXT NOT NULL,
  resolved_at        TEXT,
  diff_reported      INTEGER NOT NULL DEFAULT 0  -- shadow diff 已上报（防刷屏）
);
"""

DDL_RECOVERY_ACTIONS = """
CREATE TABLE IF NOT EXISTS recovery_actions (
  action_id       TEXT PRIMARY KEY,
  failure_id      TEXT NOT NULL REFERENCES failure_records(failure_id),
  idempotency_key TEXT NOT NULL UNIQUE,     -- recovery:{failure_id}:{action}:{retry_index}
  action          TEXT NOT NULL,
  retry_index     INTEGER NOT NULL DEFAULT 0,
  status          TEXT NOT NULL DEFAULT 'shadow_decided' CHECK (status IN
    ('shadow_decided','leased','executing','done','failed','superseded')),
  decided_by      TEXT NOT NULL DEFAULT 'recovery_controller',
  payload_json    TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL,
  executed_at     TEXT
);
"""

DDL_CIRCUIT_BREAKERS = """
CREATE TABLE IF NOT EXISTS circuit_breakers (
  scope_type   TEXT NOT NULL CHECK (scope_type IN ('task','backend','provider')),
  scope_key    TEXT NOT NULL,
  state        TEXT NOT NULL DEFAULT 'CLOSED' CHECK (state IN ('CLOSED','OPEN','HALF_OPEN')),
  failure_count INTEGER NOT NULL DEFAULT 0,
  opened_at    TEXT,
  half_open_at TEXT,
  updated_at   TEXT NOT NULL,
  PRIMARY KEY (scope_type, scope_key)
);
"""

DDL_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_failure_records_task ON failure_records(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_failure_records_class ON failure_records(failure_class)",
    "CREATE INDEX IF NOT EXISTS idx_recovery_actions_failure ON recovery_actions(failure_id)",
)

# 一级确定性规则：exit_reason 码 → (failure_class, plane, confidence)
EXIT_REASON_MAP = {
    "bridge_error": ("bridge_unavailable", "integration", 0.9),
    "dispatch_failed_retryable": ("bridge_unavailable", "integration", 0.7),
    "attempt_orphan": ("bridge_unavailable", "integration", 0.6),
    "attempt_timeout": ("worker_noncompliance", "execution", 0.5),
    "attempt_silent": ("worker_noncompliance", "execution", 0.5),
}
# stderr 关键词 → failure_class（小写匹配）
KEYWORD_MAP = (
    (("quota", "rate limit", "429", "insufficient_credit", "usage_limit",
      "额度", "no active model quota", "models exhausted", "rate-limited",
      "insufficient_quota", "shim error", "no candidate model"),
     "quota_exhausted", "integration", 0.8),
    (("websocket", "bridge", "disconnect", "abort", "connection refused"),
     "bridge_unavailable", "integration", 0.7),
    (("空交付", "no commits", "no changes", "未执行合同", "empty delivery"),
     "worker_noncompliance", "execution", 0.7),
    (("g0", "g1", "g2", "validation failed", "验收"), "validation_failure",
     "verification", 0.7),
    (("503", "502", "5xx", "server error", "overloaded", "upstream error",
      "provider_unavailable"), "provider_unavailable", "integration", 0.7),
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def migrate_up(conn) -> None:
    """幂等升级：建三张表 + 索引 + tasks.hold_until 列，重复跑不炸。"""
    if not all(_table_exists(conn, t) for t in
               ("failure_records", "recovery_actions", "circuit_breakers")):
        conn.execute("BEGIN IMMEDIATE")
        try:
            for ddl in (DDL_FAILURE_RECORDS, DDL_RECOVERY_ACTIONS,
                        DDL_CIRCUIT_BREAKERS):
                conn.execute(ddl)
            for stmt in DDL_INDEXES:
                conn.execute(stmt)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "hold_until" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN hold_until TEXT")
    # DRIFT-CLASS-20261215：老库 failure_records 的 CHECK 约束未含
    # dir_drift/origin_drift，插入即 CHECK 违例。存在旧表且 SQL 未含新类时
    # 重建表（列结构不变，仅扩 CHECK 枚举），历史行原样搬迁。
    _row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table'"
                        " AND name='failure_records'").fetchone()
    if _row and _row[0] and "'dir_drift'" not in (_row[0] or ""):
        old_cols = [r[1] for r in conn.execute(
            "PRAGMA table_info(failure_records)")]
        if old_cols:  # 已有旧表 → 重建迁移
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute("SELECT * FROM failure_records").fetchall()
                conn.execute("DROP TABLE failure_records")
                conn.execute(DDL_FAILURE_RECORDS)
                if rows:
                    keep = [c for c in old_cols if c in
                            {r[1] for r in conn.execute(
                                "PRAGMA table_info(failure_records)")}]
                    ph = ",".join("?" for _ in keep)
                    conn.executemany(
                        f"INSERT INTO failure_records ({','.join(keep)})"
                        f" VALUES ({ph})",
                        [[r[c] for c in keep] for r in rows])
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise


def classify_failure(exit_reason: str | None, evidence_text: str) -> dict:
    """一级确定性分类：exit_reason 码优先，stderr 关键词兜底。"""
    code = (exit_reason or "").strip()
    if code in EXIT_REASON_MAP:
        cls, plane, conf = EXIT_REASON_MAP[code]
        return {"failure_class": cls, "plane": plane, "confidence": conf}
    text = ((code + " " + evidence_text).lower())
    for keywords, cls, plane, conf in KEYWORD_MAP:
        if any(k in text for k in keywords):
            return {"failure_class": cls, "plane": plane, "confidence": conf}
    return {"failure_class": "unknown_failure", "plane": "execution",
            "confidence": 0.3}


class ShadowRecoveryController:
    """失败分类 + AUTO-2 接管执行；execution_enabled=False 时纯 Shadow。"""

    def __init__(self, ledger, notify=None, execution_enabled: bool | None = None,
                 breakers=None):
        self.L = ledger
        self.notify = notify or (lambda t: print(t))
        self.breakers = breakers
        if execution_enabled is None:
            execution_enabled = os.environ.get(
                "RECOVERY_EXECUTION_ENABLED", "1") not in ("0", "false", "no")
        self.execution_enabled = bool(execution_enabled)

    def tick(self) -> None:
        self._classify_new_failures()
        if self.execution_enabled:
            self._take_over_active()
        self._report_shadow_diff()

    # ---------- AUTO-2 接管：quota/provider 挂起与退避 ----------
    def _take_over_active(self) -> None:
        for fr in self.L.conn.execute(
                "SELECT failure_id, task_id, failure_class, detected_at"
                " FROM failure_records WHERE status='shadow' AND failure_class IN"
                " ('quota_exhausted','provider_unavailable')").fetchall():
            task = self.L.get_task(fr["task_id"])
            if not task or task["status"] not in ("failed", "changes_requested"):
                continue
            if fr["failure_class"] == "quota_exhausted":
                action, hold_s = "suspend_until_reset", QUOTA_HOLD_MIN * 60
                retry_index = 0
            else:
                action = "backoff_retry"
                retry_index = self.L.conn.execute(
                    "SELECT COUNT(*) c FROM recovery_actions ra"
                    " JOIN failure_records fr2 ON ra.failure_id=fr2.failure_id"
                    " WHERE fr2.task_id=? AND ra.action='backoff_retry'"
                    " AND ra.status='done'",
                    (fr["task_id"],)).fetchone()["c"]
                hold_s = backoff_delay(retry_index)
            key = f"recovery:{fr['failure_id']}:{action}:{retry_index}"
            cur = self.L.conn.execute(
                "INSERT OR IGNORE INTO recovery_actions (action_id, failure_id,"
                " idempotency_key, action, retry_index, status, created_at)"
                " VALUES (?,?,?,?,?, 'executing', ?)",
                (uuid.uuid4().hex, fr["failure_id"], key, action, retry_index,
                 _now()))
            if cur.rowcount == 0:
                # 幂等：已执行/执行中 → 跳过（崩溃重启不重复执行）；
                # 仅 shadow_decided 占位 → 原地升级为 active 执行
                st = self.L.conn.execute(
                    "SELECT status FROM recovery_actions WHERE"
                    " idempotency_key=?", (key,)).fetchone()
                if not st or st["status"] != "shadow_decided":
                    continue
                self.L.conn.execute(
                    "UPDATE recovery_actions SET status='executing',"
                    " retry_index=?, action=? WHERE idempotency_key=?",
                    (retry_index, action, key))
            self._suspend_task(fr["task_id"], hold_s, action)
            self.L.conn.execute(
                "UPDATE failure_records SET status='active' WHERE failure_id=?",
                (fr["failure_id"],))
            self.L.conn.execute(
                "UPDATE recovery_actions SET status='done', executed_at=?"
                " WHERE idempotency_key=?", (_now(), key))
            # 熔断器记账：infra 失败计入 task/backend/provider 三 scope
            self._record_breaker_failure(fr["task_id"], fr["failure_class"])
            self.notify(f"🛠 recovery 接管: task {fr['task_id'][:8]} "
                        f"{fr['failure_class']} → {action}"
                        f"（挂起 {hold_s/60:.1f} 分钟，不烧 attempt）")

    def _suspend_task(self, task_id: str, hold_s: float, action: str) -> None:
        """挂起：任务回 pending + hold_until，不创建/不烧 attempt。
        pending + hold_until 到期后调度器自然重派（自动复活）。"""
        now = datetime.now(timezone.utc)
        hold_until = (now + timedelta(seconds=hold_s)).isoformat()
        if self.L.get_task(task_id)["status"] == "failed":
            self.session_allocator.transition_task_guarded(task_id, "pending", actor_type="recovery")
        self.L.conn.execute(
            "UPDATE tasks SET hold_until=?, updated_at=? WHERE task_id=?",
            (hold_until, _now(), task_id))

    def _record_breaker_failure(self, task_id: str, failure_class: str) -> None:
        """infra 失败 → 三 scope 熔断计数（bridge_unavailable 也算 infra，
        虽仍走 retry.py 重派，但计入熔断防恢复风暴）。"""
        if self.breakers is None or failure_class not in INFRA_CLASSES:
            return
        try:
            backend = (json.loads(self.L.get_task(task_id)["contract"])
                       or {}).get("backend", "claude")
        except Exception:
            backend = "claude"
        for st, sk in (("task", task_id), ("backend", backend),
                       ("provider", backend)):
            self.breakers.record_failure(st, sk)

    def hold_active(self, task_id: str) -> bool:
        """任务当前是否处于挂起窗口（调度器据此跳过派单）。"""
        row = self.L.conn.execute(
            "SELECT hold_until FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row or not row["hold_until"]:
            return False
        try:
            return datetime.fromisoformat(row["hold_until"]) > \
                datetime.now(timezone.utc)
        except ValueError:
            return False



    # ---------- 失败识别 + 分类入账（方法归位于类内：原误嵌在 infra_attempt_ids 体内不可达） ----------
    def _classify_new_failures(self) -> None:
        """对未登记过的 attempt.failed 事件写 shadow failure_records。"""
        for ev in self.L.conn.execute(
                "SELECT event_id, aggregate_id, occurred_at, payload_json"
                " FROM events WHERE event_type='attempt.failed'"):
            row = self.L.conn.execute(
                "SELECT 1 FROM failure_records WHERE event_id=?",
                (ev["event_id"],)).fetchone()
            if row:
                continue
            att = self.L.get_attempt(ev["aggregate_id"])
            if not att:
                continue
            # 证据：exit_reason + 上轮失败门禁 output_tail（stderr 证据）
            evidence_tails = []
            for v in self.L.conn.execute(
                    "SELECT gate, status, evidence_json FROM validations"
                    " WHERE attempt_id=? AND status IN ('failed','error')",
                    (att["attempt_id"],)):
                tail = (json.loads(v["evidence_json"] or "{}")
                        .get("output_tail") or "")[-600:]
                if tail:
                    evidence_tails.append(f"[{v['gate']} {v['status']}] {tail}")
            evidence_text = " ".join(evidence_tails)
            # DRIFT-CLASS-20261215：dispatch 层对 dir_drift/origin_drift 写的是
            # artifacts + attempt.failed 事件 payload.reason，exit_reason 恒空。
            # 权威归因来自事件 payload 的 reason 字段——命中执行方向错则直接用它
            # 作 failure_class（否则被 classify_failure 误判为 unknown_failure，
            # retry 侧无法按方向错豁免 attempt 预算）。
            event_payload = json.loads(ev["payload_json"] or "{}")
            ev_reason = (event_payload.get("reason") or "").strip()
            if ev_reason in EXECUTION_DIRECTION_CLASSES:
                verdict = {"failure_class": ev_reason, "plane": "execution",
                           "confidence": 0.9}
            else:
                verdict = classify_failure(att["exit_reason"], evidence_text)
            payload = {"exit_reason": att["exit_reason"],
                       "validation_tails": evidence_tails}
            self.L.conn.execute(
                "INSERT INTO failure_records (failure_id, event_id, attempt_id,"
                " task_id, plane, failure_class, confidence, predicted_class,"
                " classifier_version, evidence_json, status, detected_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?, 'shadow', ?)",
                (uuid.uuid4().hex, ev["event_id"], att["attempt_id"],
                 att["task_id"], verdict["plane"], verdict["failure_class"],
                 verdict["confidence"], verdict["failure_class"],
                 CLASSIFIER_VERSION,
                 json.dumps(payload, ensure_ascii=False), ev["occurred_at"]))
            # shadow 决策写入 recovery_actions（status='shadow_decided'，不执行）
            fr = self.L.conn.execute(
                "SELECT failure_id FROM failure_records WHERE event_id=?",
                (ev["event_id"],)).fetchone()
            action = SHADOW_DECISIONS[verdict["failure_class"]]
            self.L.conn.execute(
                "INSERT OR IGNORE INTO recovery_actions (action_id, failure_id,"
                " idempotency_key, action, retry_index, status, created_at)"
                " VALUES (?,?,?,?,0,'shadow_decided',?)",
                (uuid.uuid4().hex, fr["failure_id"],
                 f"recovery:{fr['failure_id']}:{action}:0", action, _now()))

    # ---------- shadow 决策 vs retry.py 实际决策 diff ----------
    def _report_shadow_diff(self) -> None:
        """同窗口内对比：failure_records 的 shadow 决策 vs task 随后实际去向。"""
        agree = disagree = unobserved = 0
        rows = self.L.conn.execute(
            "SELECT failure_id, task_id, failure_class FROM failure_records"
            " WHERE status='shadow' AND diff_reported=0").fetchall()
        newly_unobserved = 0
        for fr in rows:
            actual = self._actual_decision(fr["task_id"], fr["failure_id"])
            shadow = SHADOW_DECISIONS[fr["failure_class"]]
            # unobserved 也标记 diff_reported：任务此后无决策可对比是终态事实，
            # 不需要每 tick 重复计入（2026-11-18 通知每 20s 刷 unobserved=101 噪音根因）
            self.L.conn.execute(
                "UPDATE failure_records SET diff_reported=1 WHERE failure_id=?",
                (fr["failure_id"],))
            if actual is None:
                newly_unobserved += 1
                continue
            if actual == shadow:
                agree += 1
            else:
                disagree += 1
                self.notify(
                    f"🧪 shadow diff: task {fr['task_id'][:8]} "
                    f"{fr['failure_class']} → shadow 建议 {shadow}，"
                    f"retry.py 实际 {actual}")
        # 汇总只在有真实对比结果时报告；unobserved 单独出现不再刷屏
        if agree or disagree:
            self.notify(f"🧪 shadow tick: agree={agree} disagree={disagree}"
                        f" unobserved={newly_unobserved}")

    def _actual_decision(self, task_id: str, failure_id: str) -> str | None:
        """failure_record 登记之后，该 task 的第一个调度器状态迁移。"""
        detected = self.L.conn.execute(
            "SELECT detected_at FROM failure_records WHERE failure_id=?",
            (failure_id,)).fetchone()["detected_at"]
        for ev in self.L.conn.execute(
                "SELECT event_type, occurred_at FROM events"
                " WHERE aggregate_type='task' AND aggregate_id=?"
                " AND actor_type='dispatcher' ORDER BY occurred_at",
                (task_id,)):
            if ev["occurred_at"] <= detected:
                continue
            to = ev["event_type"].removeprefix("task.")
            return ACTUAL_DECISIONS.get(to)
        return None


def infra_attempt_ids(conn) -> set[str]:
    """被判定为基础设施故障的 attempt（不计入 max_attempts 封顶）。"""
    q = ("SELECT attempt_id FROM failure_records WHERE failure_class IN "
         "(" + ",".join("?" * len(INFRA_CLASSES)) + ")"
         " AND status IN ('active','resolved')")
    return {r["attempt_id"] for r in conn.execute(q, INFRA_CLASSES)}

def execution_direction_attempt_ids(conn) -> set[str]:
    """被判定为合同执行方向错误（dir_drift/origin_drift）的 attempt。

    方向错不烧 attempt 预算（返工而非能力失败），故从 max_attempts 封顶中
    排除；但返工次数上限（reworks）另行计算不受影响，防空交付死循环。
    """
    q = ("SELECT attempt_id FROM failure_records WHERE failure_class IN "
         "(" + ",".join("?" * len(EXECUTION_DIRECTION_CLASSES)) + ")")
    return {r["attempt_id"] for r in conn.execute(q, EXECUTION_DIRECTION_CLASSES)}

