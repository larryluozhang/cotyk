"""计划区读模型（FIX-30）：GET /api/v1/plans 列表 + 详情的查询底座。

- list_plans：每 plan 取最新 revision，status 过滤可选（缺省全量），
  created_at 倒序，limit 默认 50；空表/无匹配返回 []（调用方包 {"items":[]}）；
- plan_detail：前缀解析（复用 plan_flow._resolve_plan 活跃 revision 语义）；
- 节点 = plan_json stages 与 plan_nodes/tasks 按 (plan_id, revision, stage_key)
  关联：task 存在则以 task 状态映射节点状态，否则回退 plan_nodes.status，
  再回退 stage 依赖推导的 ready/waiting；
- approval_token 只透出脱敏布尔（有则 true），绝不回传明文。

时间输出统一北京时间（UTC+8），与 ledger/api.py 读路径约定一致。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

BJT = timezone(timedelta(hours=8))

PLAN_STATUSES = (
    "proposed", "shadow_reviewed", "validated", "awaiting_approval",
    "approved", "materialized", "completed", "rejected", "cancelled",
    "superseded",
)


class PlanReadError(Exception):
    """读模型错误。code: 400 参数 / 404 不存在 / 409 前缀歧义。"""

    def __init__(self, detail: str, code: int = 404):
        super().__init__(detail)
        self.detail = detail
        self.code = code


# task 主状态 → 节点状态（UI 只认 pending/running/blocked/completed/cancelled）
_TASK_NODE_STATUS = {
    "draft": "pending", "pending": "pending",
    "dispatched": "running", "running": "running", "reviewing": "running",
    "awaiting_merge": "running",
    "changes_requested": "blocked", "blocked": "blocked", "failed": "blocked",
    "cancel_requested": "blocked",
    "merged": "completed",
    "cancelled": "cancelled", "superseded": "cancelled",
}


def _bjt(iso: str | None) -> str:
    """ISO 串 → 北京时间 ISO；解析失败原样返回。"""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BJT).isoformat()
    except ValueError:
        return iso


def _connect_ro(db: str | Path) -> sqlite3.Connection:
    from ledger import db as _db
    conn = _db.connect(str(db), read_only=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    return row is not None


def _latest_revision_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """每 plan_id 取最新 revision 的行。"""
    return conn.execute(
        "SELECT p.* FROM plans p"
        " JOIN (SELECT plan_id, MAX(revision) AS rev FROM plans"
        "       GROUP BY plan_id) latest"
        " ON latest.plan_id = p.plan_id AND latest.rev = p.revision"
    ).fetchall()


def _stage_repo(stage: dict, defaults: dict) -> str:
    overrides = stage.get("contract_overrides") or {}
    return (stage.get("repo") or overrides.get("repo")
            or defaults.get("repo") or "")


def _build_plan_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """单行 plans → 双端 parsePlan 兼容的 plan 视图（stages+nodes+dependencies）。"""
    plan_id, revision = row["plan_id"], row["revision"]
    plan_json = json.loads(row["plan_json"] or "{}")
    stages = plan_json.get("stages") or []
    defaults = plan_json.get("defaults") or {}

    node_rows = {
        r["title"]: r for r in conn.execute(
            "SELECT * FROM plan_nodes WHERE plan_id=? AND plan_revision=?",
            (plan_id, revision))
    } if _table_exists(conn, "plan_nodes") else {}
    task_rows = {
        r["stage_key"]: r for r in conn.execute(
            "SELECT * FROM tasks WHERE plan_id=? AND plan_revision=?",
            (plan_id, revision))
    } if _table_exists(conn, "tasks") else {}

    edges = []
    if _table_exists(conn, "task_dependencies"):
        task_to_stage = {t: k for k, t in
                         ((r["stage_key"], r["task_id"]) for r in task_rows.values())}
        for e in conn.execute(
                "SELECT predecessor_task_id, successor_task_id, condition"
                " FROM task_dependencies WHERE plan_id=? AND plan_revision=?",
                (plan_id, revision)):
            edges.append({
                "from": task_to_stage.get(e["predecessor_task_id"],
                                          e["predecessor_task_id"]),
                "to": task_to_stage.get(e["successor_task_id"],
                                        e["successor_task_id"]),
                "condition": e["condition"],
            })

    dep_stage_keys: dict[str, list[str]] = {}
    for e in edges:
        dep_stage_keys.setdefault(e["to"], []).append(e["from"])

    stage_views = []
    node_views = []
    for stage in stages:
        key = stage.get("key") or ""
        task = task_rows.get(key)
        node_row = node_rows.get(key)
        backend = stage.get("backend") or ""
        host = stage.get("host") or ""
        repo = _stage_repo(stage, defaults)
        if task is not None:
            node_status = _TASK_NODE_STATUS.get(task["status"], "pending")
            task_id = task["task_id"]
            # FIX-REASSIGN-REPO-TOLERANCE（#3）：已物化节点优先展示
            # tasks.contract 中实际生效的 repo/host/backend——改派后 stage
            # 值已漂移，客户端必须看到工人实际执行的仓库，而非原始 stage。
            _c = {}
            if task["contract"]:
                _c = json.loads(task["contract"])
            if _c.get("repo"):
                repo = _c["repo"]
            if _c.get("host"):
                host = _c["host"]
            if _c.get("backend"):
                backend = _c["backend"]
        elif node_row is not None:
            node_status = node_row["status"]
            task_id = node_row["task_id"] or ""
        else:
            node_status = "waiting" if dep_stage_keys.get(key) else "ready"
            task_id = ""
        route = (node_row["assigned_route"] if node_row else None) \
            or (f"{host}:{backend}" if host and backend else "")
        # FIX-36：改派后的 assigned_route 为权威路由——派生字段同步覆盖，
        # 否则旧客户端只读 host/backend/agent 会显示改派前的旧值
        if route and ":" in route:
            host, backend = route.split(":", 1)
        runtime = {
            "key": key, "backend": backend, "host": host,
            "repo": repo,
            "allowed_paths": stage.get("allowed_paths") or [],
            "status": node_status,
        }
        stage_views.append(runtime)
        node_views.append({
            "id": key or task_id,
            "node_id": (node_row["node_id"] if node_row
                        else f"{plan_id}:{revision}:{key}"),
            "stage_key": key,
            "task_id": task_id,
            "title": (node_row["title"] if node_row else key),
            "status": node_status,
            "agent": backend, "backend": backend,
            "host": host,
            "assigned_route": route,
            "dependencies": dep_stage_keys.get(key, []),
        })

    token = row["approval_token"] if "approval_token" in row.keys() else None
    objective = row["objective"] or ""
    raw_status = row["status"]
    started_raw = row["started_at"] if "started_at" in row.keys() else None
    # FIX-32：派生状态标签——completed/running 由列状态推导，
    # 其余透出原状态（awaiting_approval/approved/materialized 未启动等）
    if raw_status == "materialized" and started_raw:
        status_label = "running"
    else:
        status_label = raw_status
    return {
        "id": plan_id, "plan_id": plan_id, "revision": revision,
        "objective": objective, "title": objective or plan_id,
        "status": raw_status,
        "status_label": status_label,
        "mode": row["mode"], "risk": row["risk"],
        "run_mode": row["run_mode"] if "run_mode" in row.keys() else "",
        "run_at": row["run_at"] if "run_at" in row.keys() else "",
        "scheduled_at": row["run_at"] if "run_at" in row.keys() else "",
        "created_by": row["created_by"] or "",
        "created_at": _bjt(row["created_at"]),
        "approved_by": row["approved_by"] or "",
        "approved_at": _bjt(row["approved_at"]),
        "materialized_at": _bjt(row["materialized_at"]),
        "started_at": _bjt(row["started_at"]) if "started_at" in row.keys() else "",
        "completed_at": _bjt(row["completed_at"])
        if "completed_at" in row.keys() else "",
        "blocked_reason": (row["start_blocked_reason"]
                           if "start_blocked_reason" in row.keys() else "") or "",
        # 脱敏标记：有 token 则 true，绝不回传明文
        "approval_token": bool(token),
        "stages": stage_views,
        "nodes": node_views,
        "dependencies": edges,
    }


def list_plans(status: Optional[str] = None, limit: int = 50,
               db: str | Path = "") -> list[dict]:
    """计划列表：最新 revision/行，status 过滤可选，created_at 倒序。"""
    if status is not None:
        normalized = status.strip().lower()
        if normalized not in PLAN_STATUSES:
            raise PlanReadError(
                f"status 非法: {status!r}（合法：{'/'.join(PLAN_STATUSES)}）", 400)
        status = normalized
    if limit < 1 or limit > 1000:
        raise PlanReadError("limit 须在 1..1000", 400)
    conn = _connect_ro(db)
    try:
        if not _table_exists(conn, "plans"):
            return []
        rows = _latest_revision_rows(conn)
        items = []
        for row in rows:
            if status is not None and row["status"] != status:
                continue
            items.append(_build_plan_view(conn, row))
        items.sort(key=lambda p: p["created_at"], reverse=True)
        return items[:limit]
    finally:
        conn.close()


def plan_detail(prefix: str, db: str | Path = "") -> dict:
    """单 plan 详情：前缀解析活跃/最新 revision，同列表结构。"""
    from ledger.plan_flow import _resolve_plan
    conn = _connect_ro(db)
    try:
        if not _table_exists(conn, "plans"):
            raise PlanReadError(f"计划不存在: {prefix}", 404)
        try:
            row = _resolve_plan(conn, prefix, error_cls=PlanReadError)
        except PlanReadError:
            raise
        except Exception as e:  # 兜底保持路由契约
            raise PlanReadError(str(e), 409) from e
        return _build_plan_view(conn, row)
    finally:
        conn.close()
