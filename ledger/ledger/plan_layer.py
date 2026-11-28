"""计划层（Plan Layer）：Plan 作为 tasks 的父对象（多 Stage 方案）。

- plans / task_dependencies / plan_validations 三张新表 + tasks 加三列；
- 状态机 PLAN_TRANSITIONS 仅由本层定义，不动既有 task/attempt 状态机；
- migrate_up/migrate_down 幂等、单事务，deck 服务重启即无损升级；
- 计划级验收 gate 用 P0-P5，与 attempt 级 validations（G0/G1/G2）并存，不许混用。
"""
from __future__ import annotations

import hashlib
import json

PLAN_SCHEMA_VERSION = 1

PLAN_STATUSES = (
    "proposed", "shadow_reviewed", "validated", "awaiting_approval",
    "approved", "materialized", "completed", "rejected", "cancelled",
    "superseded",
)

PLAN_MODES = ("M0", "M1", "M2", "M3")
PLAN_RISKS = ("low", "medium", "high")

PLAN_TRANSITIONS = {
    "proposed": {"shadow_reviewed", "validated", "rejected", "cancelled", "superseded"},
    "shadow_reviewed": {"validated", "rejected", "cancelled", "superseded"},
    "validated": {"awaiting_approval", "rejected", "cancelled", "superseded"},
    "awaiting_approval": {"approved", "rejected", "cancelled", "superseded"},
    "approved": {"materialized", "cancelled", "superseded"},
    "materialized": {"completed", "superseded"},
    "completed": set(), "rejected": set(), "cancelled": set(),
    "superseded": set(),
}

PLAN_EVENTS = (
    "plan_proposed", "plan_reviewed", "plan_approved",
    "plan_materialized", "plan_completed", "plan_rejected",
    "plan_superseded",
)

PLAN_GATES = ("P0", "P1", "P2", "P3", "P4", "P5")

# FIX-13a：发布/停放/调度/依赖门禁（run_mode/plan_nodes）
RUN_MODES = ("auto", "manual", "scheduled")
NODE_STATUSES = ("ready", "waiting", "running", "blocked", "completed")
VALID_HOSTS = ("mac", "146", "deck")
VALID_BACKENDS = ("claude", "codex", "kimi")
VALID_ROUTES = {f"{h}:{b}" for h in VALID_HOSTS for b in VALID_BACKENDS}

DEPENDENCY_CONDITIONS = ("completed", "gates_passed", "merged")

ON_FAILURE_POLICIES = ("block", "cancel_descendants", "continue_with_warning", "skip_optional")

# ---------- DDL ----------

DDL_PLANS = """
CREATE TABLE IF NOT EXISTS plans (
  plan_id                  TEXT NOT NULL,
  revision                 INTEGER NOT NULL,
  schema_version           INTEGER NOT NULL DEFAULT 1,
  objective                TEXT NOT NULL,
  mode                     TEXT NOT NULL CHECK (mode IN ('M0','M1','M2','M3')),
  risk                     TEXT NOT NULL CHECK (risk IN ('low','medium','high')),
  status                   TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN
    ('proposed','shadow_reviewed','validated','awaiting_approval','approved',
     'materialized','completed','rejected','cancelled','superseded')),
  plan_json                TEXT NOT NULL,
  dependency_snapshot      TEXT,
  plan_hash                TEXT NOT NULL,
  dependency_snapshot_hash TEXT,
  created_by               TEXT,
  created_at               TEXT NOT NULL,
  approved_by              TEXT,
  approved_at              TEXT,
  materialized_at          TEXT,
  PRIMARY KEY (plan_id, revision)
);
"""

DDL_TASK_DEPENDENCIES = """
CREATE TABLE IF NOT EXISTS task_dependencies (
  dependency_id        TEXT PRIMARY KEY,
  plan_id              TEXT,
  plan_revision        INTEGER,
  predecessor_task_id  TEXT NOT NULL REFERENCES tasks(task_id),
  successor_task_id    TEXT NOT NULL REFERENCES tasks(task_id),
  condition            TEXT NOT NULL CHECK (condition IN
    ('completed','gates_passed','merged')),
  required_gates       TEXT,
  on_failure           TEXT NOT NULL DEFAULT 'block' CHECK (on_failure IN
    ('block','cancel_descendants','continue_with_warning','skip_optional')),
  created_at           TEXT NOT NULL,
  UNIQUE (plan_id, plan_revision, predecessor_task_id, successor_task_id),
  CHECK (predecessor_task_id <> successor_task_id),
  FOREIGN KEY (plan_id, plan_revision) REFERENCES plans(plan_id, revision)
);
"""

DDL_PLAN_NODES = """
CREATE TABLE IF NOT EXISTS plan_nodes (
  node_id        TEXT PRIMARY KEY,
  plan_id        TEXT NOT NULL,
  plan_revision  INTEGER NOT NULL,
  seq            INTEGER NOT NULL,
  title          TEXT NOT NULL,
  assigned_route TEXT,
  depends_on     TEXT NOT NULL DEFAULT '[]',   -- JSON：前序标识列表
  acceptance     TEXT,
  status         TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN
    ('ready','waiting','running','blocked','completed')),
  task_id        TEXT,
  updated_at     TEXT NOT NULL,
  FOREIGN KEY (plan_id, plan_revision) REFERENCES plans(plan_id, revision)
);
"""

DDL_PLAN_VALIDATIONS = """
CREATE TABLE IF NOT EXISTS plan_validations (
  validation_id     TEXT PRIMARY KEY,
  plan_id           TEXT NOT NULL,
  plan_revision     INTEGER NOT NULL,
  validator_type    TEXT NOT NULL CHECK (validator_type IN ('rule','llm_reviewer','human')),
  validator_id      TEXT,
  validator_version TEXT,
  gate              TEXT NOT NULL CHECK (gate IN ('P0','P1','P2','P3','P4','P5')),
  verdict           TEXT NOT NULL CHECK (verdict IN ('pass','warning','reject')),
  input_hash        TEXT,
  result_json       TEXT NOT NULL DEFAULT '{}',
  created_at        TEXT NOT NULL,
  FOREIGN KEY (plan_id, plan_revision) REFERENCES plans(plan_id, revision)
);
"""

DDL_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_task_dependencies_successor"
    " ON task_dependencies(successor_task_id);",
    "CREATE INDEX IF NOT EXISTS idx_task_dependencies_predecessor"
    " ON task_dependencies(predecessor_task_id);",
    "CREATE INDEX IF NOT EXISTS idx_plan_validations_plan"
    " ON plan_validations(plan_id, plan_revision);",
    "CREATE INDEX IF NOT EXISTS idx_plan_nodes_plan"
    " ON plan_nodes(plan_id, plan_revision);",
    # tasks 的 stage 维度：同一 plan revision 内 stage_key 唯一
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_plan_stage"
    " ON tasks(plan_id, plan_revision, stage_key) WHERE plan_id IS NOT NULL;",
]

# events 表无需改：计划事件复用 aggregate_type='plan'（见 PLAN_EVENTS）


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _table_exists(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    return row is not None


def _run(conn, *scripts: str) -> None:
    """逐条执行 DDL（executescript 会隐式 COMMIT，破坏单事务语义）。"""
    for script in scripts:
        for stmt in script.split(";"):
            stmt = stmt.strip()
            if stmt and not stmt.startswith("--"):
                conn.execute(stmt)


def migrate_up(conn) -> None:
    """幂等升级：建三张新表 + tasks 加三列 + 索引；全程单事务。

    注意：E2.1 遗留的同名旧 task_dependencies（6 列布局）若存在，
    改名为 task_dependencies_legacy（数据保留），新表占用 spec 名。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _table_exists(conn, "task_dependencies") and "dependency_id" not in _columns(conn, "task_dependencies"):
            if not _table_exists(conn, "task_dependencies_legacy"):
                conn.execute(
                    "ALTER TABLE task_dependencies RENAME TO task_dependencies_legacy")
        _run(conn, DDL_PLANS)
        # T6a：审批令牌列（明文，幂等补列）
        if "approval_token" not in _columns(conn, "plans"):
            conn.execute("ALTER TABLE plans ADD COLUMN approval_token TEXT")
        # T6b：批组令牌 + 快照（JSON [{mr_id, head_sha}]，幂等补列）
        plans_cols = _columns(conn, "plans")
        for col in ("batch_token", "batch_mrs"):
            if col not in plans_cols:
                conn.execute(f"ALTER TABLE plans ADD COLUMN {col} TEXT")
        # FIX-13a：发布/停放/调度列（幂等补列）；plan_nodes 子表
        plans_cols = _columns(conn, "plans")
        for col, ddl in (
            ("run_mode", "ALTER TABLE plans ADD COLUMN run_mode TEXT"
             " NOT NULL DEFAULT 'manual'"),
            ("run_at", "ALTER TABLE plans ADD COLUMN run_at TEXT"),
            ("assigned_route", "ALTER TABLE plans ADD COLUMN assigned_route TEXT"),
            ("started_at", "ALTER TABLE plans ADD COLUMN started_at TEXT"),
            ("start_blocked_reason",
             "ALTER TABLE plans ADD COLUMN start_blocked_reason TEXT"),
            ("sched_last_notify",
             "ALTER TABLE plans ADD COLUMN sched_last_notify TEXT"),
            # FIX-32：终态闭环（幂等补列）
            ("completed_at", "ALTER TABLE plans ADD COLUMN completed_at TEXT"),
        ):
            if col not in plans_cols:
                conn.execute(ddl)
        _run(conn, DDL_PLAN_NODES)
        tasks_cols = _columns(conn, "tasks")
        for col, ddl in (
            ("plan_id", "ALTER TABLE tasks ADD COLUMN plan_id TEXT"),
            ("plan_revision", None),  # E2.1 起已有该列
            ("stage_key", "ALTER TABLE tasks ADD COLUMN stage_key TEXT"),
        ):
            if col == "plan_revision":
                continue
            if col not in tasks_cols:
                conn.execute(ddl)
        _run(conn, DDL_TASK_DEPENDENCIES)
        _run(conn, DDL_PLAN_VALIDATIONS)
        for stmt in DDL_INDEXES:
            conn.execute(stmt)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def migrate_down(conn) -> None:
    """幂等降级：删新表/新索引、删 tasks 三列、还原 legacy 表名。单事务。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _run(conn, """
DROP INDEX IF EXISTS idx_tasks_plan_stage;
DROP INDEX IF EXISTS idx_plan_nodes_plan;
DROP INDEX IF EXISTS idx_plan_validations_plan;
DROP TABLE IF EXISTS plan_nodes;
DROP INDEX IF EXISTS idx_task_dependencies_predecessor;
DROP INDEX IF EXISTS idx_task_dependencies_successor;
DROP TABLE IF EXISTS plan_validations;
DROP TABLE IF EXISTS task_dependencies;
DROP TABLE IF EXISTS plans;
""")
        tasks_cols = _columns(conn, "tasks")
        for col in ("plan_id", "stage_key"):
            if col in tasks_cols:
                # SQLite 3.35+ 支持 DROP COLUMN；老版本走重建
                try:
                    conn.execute(f"ALTER TABLE tasks DROP COLUMN {col}")
                except Exception:
                    _rebuild_tasks_without(conn, [c for c in ("plan_id", "stage_key") if c in _columns(conn, "tasks")])
                    break
        if _table_exists(conn, "task_dependencies_legacy") and not _table_exists(conn, "task_dependencies"):
            conn.execute(
                "ALTER TABLE task_dependencies_legacy RENAME TO task_dependencies")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _rebuild_tasks_without(conn, drop_cols: list[str]) -> None:
    """老 SQLite 的 DROP COLUMN 兜底：重建 tasks 表（保留全部行）。"""
    cols = [r for r in conn.execute("PRAGMA table_info(tasks)")]
    keep = [r[1] for r in cols if r[1] not in drop_cols]
    col_defs = ", ".join(
        f"{r[1]} {r[2]}" + (" PRIMARY KEY" if r[5] else "") for r in cols if r[1] in keep)
    conn.execute("ALTER TABLE tasks RENAME TO tasks_migrating")
    conn.execute(f"CREATE TABLE tasks ({col_defs})")
    conn.execute(
        f"INSERT INTO tasks ({', '.join(keep)}) SELECT {', '.join(keep)} FROM tasks_migrating")
    conn.execute("DROP TABLE tasks_migrating")


def canonical_plan_json(plan: dict) -> str:
    """规范化 plan JSON（键排序、紧凑分隔符）——plan_hash 的唯一输入。"""
    return json.dumps(plan, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def plan_hash(plan: dict) -> str:
    """对规范化 plan JSON 求 sha256，返回 'sha256:<hex>'（与 core._hash 一致）。"""
    digest = hashlib.sha256(canonical_plan_json(plan).encode()).hexdigest()
    return "sha256:" + digest
