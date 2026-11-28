"""DAG v0：依赖感知调度（Ready 判定 + SHA 快照 + stale 检测）。

定位（T5 定稿）：不做独立 DAG 引擎，只给调度器/门禁加依赖感知：
- dependencies_of / successors_of：读 task_dependencies（计划层 DAG 边）；
- dependency_satisfied(task_ready)：三种 condition 的判定；
- upstream_shas：每个前驱的"当前代表 SHA"（MR head_sha 优先，退化为
  最新 completed attempt 的 worktree HEAD；查不到跳过，不猜）；
- dependency_snapshot：派单时冻结 {"snapshot_version":1,"dependencies":[...]}；
- stale_check：快照 sha vs 当前 sha，非空且不同 → stale（查不出 ≠ 过期）；
- propagate_failure：on_failure=block 语义（前驱 failed/cancelled → 后继
  写 dependency_blocked 事件保持 pending，人工决定；不自动放行/自动 rebase）。

明确不做（v1）：条件表达式依赖、条件分支 DSL、循环、动态子图、
跨 plan DAG、可视化、自动 rebase。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

# 前驱明确失败终态（on_failure 触发面）
FAILURE_TERMINAL = ("failed", "cancelled")
# 这些 attempt 状态不算"当前有效 attempt"（gates_passed 判定用）
INVALID_ATTEMPT_STATUS = ("failed", "lost", "cancelled", "cancel_requested",
                          "cancelled_with_recovery_required", "stale",
                          "superseded")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def record_event(L, task_id: str, event_type: str, payload: dict,
                 *, dedup: bool = True) -> bool:
    """写 task 聚合事件；dedup=True 时同 aggregate+event_type 已存在则跳过。"""
    if dedup:
        seen = L.conn.execute(
            "SELECT 1 FROM events WHERE aggregate_type='task'"
            " AND aggregate_id=? AND event_type=? LIMIT 1",
            (task_id, event_type)).fetchone()
        if seen:
            return False
    now = _now()
    # CAS 版本列与事件版本彻底分离（R2.5）：tasks.version 只服务状态机 CAS，
    # aggregate_version 走统一 writer 的 heads 分配轨道。
    L.conn.execute("UPDATE tasks SET version=version+1, updated_at=?"
                   " WHERE task_id=?", (now, task_id))
    # R2.5：版本走统一 writer（heads upsert RETURNING），不再借行版本
    from ledger import event_writer as _event_writer
    _event_writer.insert_event(
        L.conn, "task", task_id, event_type, actor_type="dispatcher",
        occurred_at=now, recorded_at=now, payload=payload)
    return True


# ---------- DAG 边查询 ----------
def dependencies_of(L, task_id: str) -> list[dict]:
    """task 的有效依赖边（有 plan_id 时按其 plan_revision 过滤）。"""
    t = L.conn.execute("SELECT plan_id, plan_revision FROM tasks"
                       " WHERE task_id=?", (task_id,)).fetchone()
    if t and t["plan_id"]:
        rows = L.conn.execute(
            "SELECT dependency_id, plan_id, plan_revision, created_at,"
            " predecessor_task_id, successor_task_id, condition,"
            " required_gates, on_failure FROM task_dependencies"
            " WHERE successor_task_id=? AND plan_id=? AND plan_revision=?"
            " ORDER BY created_at, dependency_id",
            (task_id, t["plan_id"], t["plan_revision"])).fetchall()
        return [dict(r) for r in rows]
    rows = L.conn.execute(
        "SELECT dependency_id, plan_id, plan_revision, created_at,"
        " predecessor_task_id, successor_task_id, condition,"
        " required_gates, on_failure FROM task_dependencies"
        " WHERE successor_task_id=?"
        " ORDER BY plan_revision, created_at, dependency_id",
        (task_id,)).fetchall()
    # 无 plan 归属：同一前驱取最新 revision 的边
    latest: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        p = d["predecessor_task_id"]
        cur = latest.get(p)
        if cur is None or d["plan_revision"] >= cur["plan_revision"]:
            latest[p] = d
    return sorted(latest.values(),
                  key=lambda d: (d["created_at"], d["dependency_id"]))


def successors_of(L, task_id: str) -> list[dict]:
    """依赖 task 的后继边（全 revision；失败传播需覆盖所有后继）。"""
    rows = L.conn.execute(
        "SELECT dependency_id, plan_id, plan_revision, created_at,"
        " predecessor_task_id, successor_task_id, condition,"
        " required_gates, on_failure FROM task_dependencies"
        " WHERE predecessor_task_id=?"
        " ORDER BY plan_revision, created_at, dependency_id",
        (task_id,)).fetchall()
    latest: dict[tuple, dict] = {}
    for r in rows:
        d = dict(r)
        k = (d["plan_id"] or "", d["successor_task_id"])
        cur = latest.get(k)
        if cur is None or d["plan_revision"] >= cur["plan_revision"]:
            latest[k] = d
    return sorted(latest.values(),
                  key=lambda d: (d["created_at"], d["dependency_id"]))


def _required_gates(dep: dict) -> list[str]:
    try:
        return [g for g in json.loads(dep.get("required_gates") or "[]")]
    except (json.JSONDecodeError, TypeError):
        return []


# ---------- Ready 判定 ----------
def dependency_satisfied(L, dep: dict) -> bool:
    pre = dep["predecessor_task_id"]
    cond = dep["condition"]
    trow = L.conn.execute("SELECT status FROM tasks WHERE task_id=?",
                          (pre,)).fetchone()
    if trow is None:
        return False
    status = trow["status"]
    if cond == "completed":
        return status in ("awaiting_merge", "merged")
    if cond == "merged":
        return status == "merged"
    if cond == "gates_passed":
        att = L.latest_attempt(pre)
        if not att or att["status"] in INVALID_ATTEMPT_STATUS:
            return False
        gates = _required_gates(dep) or ["G0", "G1"]
        for gate in gates:
            row = L.conn.execute(
                "SELECT status FROM validations WHERE attempt_id=? AND gate=?"
                " AND stale=0 ORDER BY created_at DESC LIMIT 1",
                (att["attempt_id"], gate)).fetchone()
            if row is None or row["status"] != "passed":
                return False
        return True
    return False  # 未知 condition：保守视为未满足


def unsatisfied_dependencies(L, task_id: str) -> list[dict]:
    return [d for d in dependencies_of(L, task_id)
            if not dependency_satisfied(L, d)]


def task_ready(L, task_id: str) -> bool:
    return not unsatisfied_dependencies(L, task_id)


# ---------- SHA 快照 ----------
def _attempt_host(att: dict) -> str:
    return (att.get("host_id") or "").split(":")[0]


def upstream_shas(L, task_id: str, *, bridges=None, ssh=None) -> list[tuple]:
    """每个前驱的当前代表 SHA：MR head_sha（'|' 前段）优先；无 MR 则
    最新 completed attempt 的 worktree HEAD。全部查不到 → 空列表
    （调用方视为无快照可用，不误判 stale）。"""
    out: list[tuple] = []
    for dep in dependencies_of(L, task_id):
        sha = _predecessor_sha(L, dep["predecessor_task_id"],
                               bridges=bridges, ssh=ssh)
        if sha:
            out.append((dep["predecessor_task_id"], sha))
    return out


def _predecessor_sha(L, pre: str, *, bridges=None, ssh=None) -> str:
    mr = L.conn.execute(
        "SELECT head_sha FROM merge_requests WHERE task_id=?"
        " ORDER BY created_at DESC LIMIT 1", (pre,)).fetchone()
    if mr and (mr["head_sha"] or "").split("|")[0]:
        return mr["head_sha"].split("|")[0]
    att = L.conn.execute(
        "SELECT attempt_id, session_key, workspace_id, host_id FROM attempts"
        " WHERE task_id=? AND status='completed' AND session_key != ''"
        " ORDER BY attempt_no DESC LIMIT 1", (pre,)).fetchone()
    if att is None:
        return ""
    bridge = (bridges or {}).get(att["host_id"] or "")
    if bridge is None:
        return ""
    try:
        wt = bridge.get_worktree(att["session_key"])
        path = (wt or {}).get("path") or ""
    except Exception:
        return ""
    if not path:
        return ""
    if ssh is None:
        return ""
    try:
        rc, out = ssh(_attempt_host(dict(att)),
                      f"git -C {path} rev-parse HEAD")
    except Exception:
        return ""
    if rc != 0 or not out.strip():
        return ""
    return out.strip().splitlines()[-1].strip()


def dependency_snapshot(L, task_id: str, *, bridges=None, ssh=None) -> str:
    """派单时冻结的依赖快照 JSON（上游无 sha 时该依赖项 sha 记 ""）。"""
    cur = dict(upstream_shas(L, task_id, bridges=bridges, ssh=ssh))
    deps = []
    for dep in dependencies_of(L, task_id):
        deps.append({"task_id": dep["predecessor_task_id"],
                     "condition": dep["condition"],
                     "sha": cur.get(dep["predecessor_task_id"], "")})
    return json.dumps({"snapshot_version": 1, "dependencies": deps},
                      ensure_ascii=False)


# ---------- stale 检测 ----------
def latest_snapshot(L, task_id: str) -> dict | None:
    """该 task 最新 attempt 的 dependency_snapshot（解析失败视为无快照）。"""
    att = L.latest_attempt(task_id)
    if not att:
        return None
    raw = att.get("dependency_snapshot") or ""
    if not raw:
        return None
    try:
        snap = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(snap, dict) or not snap.get("dependencies"):
        return None
    return snap


def stale_check(L, task_id: str, *, bridges=None, ssh=None) -> list[dict]:
    """保守 stale 判定：最新快照中非空 sha 与上游当前 sha 不同 → stale。

    无快照 / 上游 sha 查不到 → 不 stale（查不出 ≠ 过期）。
    返回 stale 依赖列表 [{"task_id","snapshot_sha","current_sha"}]。
    """
    snap = latest_snapshot(L, task_id)
    if not snap:
        return []
    cur = dict(upstream_shas(L, task_id, bridges=bridges, ssh=ssh))
    stale = []
    for dep in snap.get("dependencies") or []:
        old = dep.get("sha") or ""
        if not old:
            continue
        new = cur.get(dep.get("task_id") or "")
        if new and new != old:
            stale.append({"task_id": dep["task_id"],
                          "snapshot_sha": old, "current_sha": new})
    return stale


# ---------- on_failure（v1 仅 block 语义） ----------
def propagate_failure(L, notify=None) -> list[str]:
    """前驱进入明确失败终态 → 后继写 dependency_blocked 并保持 pending。

    continue_with_warning/skip_optional 同样只写事件 + notify 提示人工，
    不自动放行。返回新写事件的后继 task_id 列表。
    """
    released: list[str] = []
    marks = ",".join("?" for _ in FAILURE_TERMINAL)
    for r in L.conn.execute(
            f"SELECT task_id FROM tasks WHERE status IN ({marks})",
            FAILURE_TERMINAL):
        for dep in successors_of(L, r["task_id"]):
            succ = dep["successor_task_id"]
            fired = record_event(L, succ, "dependency_blocked", {
                "predecessor_task_id": r["task_id"],
                "predecessor_status": L.get_task(r["task_id"])["status"],
                "on_failure": dep["on_failure"]})
            if not fired:
                continue
            released.append(succ)
            if notify and dep["on_failure"] in ("continue_with_warning",
                                                "skip_optional"):
                notify(f"⚠️ 前驱 {r['task_id'][:8]} 已失败，后继 {succ[:8]} "
                       f"on_failure={dep['on_failure']} 需人工决定是否放行")
    return released
