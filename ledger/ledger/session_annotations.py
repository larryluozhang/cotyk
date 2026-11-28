"""SESSION-ANNOT：会话注解层——"会话是什么"的语义收归控制面。

账本是 session↔task↔plan 映射的 SSOT（task_sessions / attempts），桥侧
（native/联邦化/第三方）打不了调度归组标记，于是由这里统一回答：
这个会话 id 是谁（dispatch_worker / adhoc）、属于哪个任务/计划、
真标题是什么、跑在哪个分支。

解析策略（对每个请求的 id 逐一尝试，命中即止）：
1. task_sessions.session_id 精确匹配；
2. attempts.session_key 匹配（native 视图 id 常落在这，桥侧回调不动）；
3. 双视图归一：task_sessions.alt_session_ids（JSON 数组）命中，
   同一绑定的两个视图 id 注解为同一工人。

未知 id 返回空注解 {}（kind 缺省即 adhoc 的反面：完全不知道）。
"""
from __future__ import annotations

import json
import sqlite3


def register_alt_session_id(conn: sqlite3.Connection, session_id: str,
                            alt_id: str) -> bool:
    """把 native 视图 id 登记进同一绑定的 alt_session_ids（幂等，桥回调/对账调用）。"""
    if not session_id or not alt_id or session_id == alt_id:
        return False
    row = conn.execute("SELECT alt_session_ids FROM task_sessions"
                       " WHERE session_id=?", (session_id,)).fetchone()
    if row is None:
        return False
    current = json.loads(row[0]) if row[0] else []
    if alt_id in current:
        return False
    current.append(alt_id)
    conn.execute("UPDATE task_sessions SET alt_session_ids=?, updated_at="
                 "COALESCE((SELECT MAX(updated_at) FROM task_sessions"
                 " WHERE session_id=?), datetime('now'))"
                 " WHERE session_id=?",
                 (json.dumps(current, ensure_ascii=False), session_id,
                  session_id))
    conn.commit()
    return True


def _annotation_from_task(conn: sqlite3.Connection, task_id: str,
                          binding: dict | None) -> dict:
    task = conn.execute("SELECT task_id, title, status, plan_id FROM tasks"
                        " WHERE task_id=?", (task_id,)).fetchone()
    if task is None:
        return {}
    plan = conn.execute("SELECT objective FROM plans WHERE plan_id=?"
                        " ORDER BY revision DESC LIMIT 1",
                        (task["plan_id"],)).fetchone() if task["plan_id"] else None
    branch = None
    if binding:
        try:
            target = json.loads(binding.get("resolved_target_json") or "{}")
        except (TypeError, ValueError):
            target = {}
        branch = (target.get("worktree_branch") or target.get("branch")
                  or target.get("target_branch"))
    if not branch:
        contract = conn.execute("SELECT contract FROM tasks WHERE task_id=?",
                                (task_id,)).fetchone()
        try:
            payload = json.loads(contract["contract"]) if contract else {}
        except (TypeError, ValueError):
            payload = {}
        branch = payload.get("target_branch") or payload.get("branch")
    return {
        "kind": "dispatch_worker",
        "task_id": task["task_id"],
        "task_title": task["title"],
        "plan_id": task["plan_id"],
        "plan_objective": plan["objective"] if plan else None,
        "task_status": task["status"],
        "worktree_branch": branch,
    }


def _binding_by_session_id(conn: sqlite3.Connection, sid: str) -> dict | None:
    row = conn.execute("SELECT * FROM task_sessions WHERE session_id=?",
                       (sid,)).fetchone()
    return dict(row) if row else None


def _binding_by_alt(conn: sqlite3.Connection, sid: str) -> dict | None:
    row = conn.execute("SELECT * FROM task_sessions WHERE alt_session_ids LIKE ?"
                       " ORDER BY created_at DESC LIMIT 1",
                       ('%"' + sid + '"%',)).fetchone()
    return dict(row) if row else None


def _task_by_attempt_session_key(conn: sqlite3.Connection, sid: str) -> dict | None:
    row = conn.execute(
        "SELECT task_id FROM attempts WHERE session_key=?"
        " ORDER BY created_at DESC LIMIT 1", (sid,)).fetchone()
    return dict(row) if row else None


def get_annotations(conn: sqlite3.Connection, ids: list[str]) -> dict:
    """批量注解：{请求 id: 注解 dict}；未识别的 id 值为 {}。"""
    result: dict[str, dict] = {}
    seen_tasks: dict[str, dict] = {}
    for sid in ids:
        sid = (sid or "").strip()
        if not sid:
            continue
        binding = _binding_by_session_id(conn, sid)
        if binding:
            ann = seen_tasks.get(binding["task_id"])
            if ann is None:
                ann = _annotation_from_task(conn, binding["task_id"], binding)
                seen_tasks[binding["task_id"]] = ann
            result[sid] = ann
            continue
        # 双视图归一：alt_session_ids 登记过的 native 视图 id
        binding = _binding_by_alt(conn, sid)
        if binding:
            ann = seen_tasks.get(binding["task_id"])
            if ann is None:
                ann = _annotation_from_task(conn, binding["task_id"], binding)
                seen_tasks[binding["task_id"]] = ann
            result[sid] = ann
            continue
        # attempts.session_key 兜底（native 桥回调落库的视图 id）
        attempt = _task_by_attempt_session_key(conn, sid)
        if attempt:
            ann = seen_tasks.get(attempt["task_id"])
            if ann is None:
                ann = _annotation_from_task(conn, attempt["task_id"], None)
                seen_tasks[attempt["task_id"]] = ann
            result[sid] = ann
            continue
        result[sid] = {}
    return result
