"""FIX-18 缺口1 ledger 侧配合：未完结 turn 的 watchdog 重挂数据源。

问题：桥进程重启后内存 watchdog 任务蒸发，静默丢的 turn 永不再发
（2026-11-18 FIX-14/15 空转 6h 根因）。权威的未完结 turn 记录在
session_turns 表（REQUESTED/SUBMITTED/UNKNOWN ≠ COMPLETED）。

本模块把待重挂 turn 组装成 kind=watchdog_rearm 任务书（含可直接重发的
完整 prompt：worktree 铁律 guard + 合同 prompt + 返工评审意见），
经 GET /api/v1/session-turns/pending 暴露给桥：启动时扫描本地
session_meta 里派单标记的会话，命中即重新 send → _start_turn 自然补挂
FIX-10 看门狗。幂等由两端兜底：ledger 侧按 updated_at 陈旧度过滤，
桥侧重发前跳过 busy 会话。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

# attempt 活跃状态：只有还在跑的 attempt 的丢 turn 才值得重发
ACTIVE_ATTEMPT_STATES = ("launching", "running", "suspected")
# 任务状态白名单：blocked/cancelled 等任务的重挂无意义
REARMABLE_TASK_STATES = ("dispatched", "running", "reviewing")


def _bjt(iso: str) -> str:
    """ISO(UTC) → 北京时间 ISO（全局时间规矩：展示一律 UTC+8）。"""
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "+08:00")
    except (TypeError, ValueError):
        return iso or ""


def _rework_extra(conn, task_id: str) -> str:
    """与 RetryManager.rework_prompt_extra 同源：最近一次 rework_feedback 意见。"""
    row = conn.execute(
        "SELECT meta_json FROM artifacts WHERE task_id=? AND"
        " kind='rework_feedback' ORDER BY created_at DESC LIMIT 1",
        (task_id,)).fetchone()
    if not row:
        return ""
    import json
    comments = json.loads(row["meta_json"]).get("comments", [])
    if not comments:
        return ""
    return ("\n\n上轮验收未过，请按以下意见返工（不要重复已通过的改动）：\n"
            + "\n".join(comments))


def _guard(workspace_path: str) -> str:
    if not workspace_path:
        return ""
    return ("【工作目录铁律】你的唯一工作目录是 worktree：" + workspace_path
            + "。所有文件修改、创建、删除必须在该目录内完成。"
              "合同中的 repo 路径是主克隆，绝对禁止修改——写在那里等于没交。\n\n")


def pending_watchdog_turns(conn, *, stale_minutes: int = 10,
                           limit: int = 50) -> list[dict]:
    """未完结且已陈旧的 turn → watchdog_rearm 任务书列表（按陈旧度升序）。"""
    cutoff = (datetime.now(timezone.utc)
              - timedelta(minutes=stale_minutes)).isoformat()
    rows = conn.execute(
        "SELECT t.idempotency_key, t.state, t.updated_at AS turn_updated,"
        "       t.turn_sequence,"
        "       b.id AS binding_id, b.session_id, b.workspace_path,"
        "       a.attempt_id, a.status AS attempt_status,"
        "       k.task_id, k.title, k.status AS task_status, k.contract"
        " FROM session_turns t"
        " JOIN task_sessions b ON b.id = t.binding_id"
        " JOIN attempts a ON a.attempt_id = t.attempt_id"
        " JOIN tasks k ON k.task_id = b.task_id"
        " WHERE t.state != 'COMPLETED' AND b.session_id IS NOT NULL"
        "   AND b.session_id != ''"
        " ORDER BY t.updated_at ASC").fetchall()
    items = []
    for r in rows:
        if r["attempt_status"] not in ACTIVE_ATTEMPT_STATES:
            continue
        if r["task_status"] not in REARMABLE_TASK_STATES:
            continue
        if (r["turn_updated"] or "") > cutoff:
            continue  # 还新鲜：可能只是 turn 正常在跑，不重发
        try:
            import json
            contract = json.loads(r["contract"] or "{}")
        except ValueError:
            contract = {}
        prompt = (_guard(r["workspace_path"]) + contract.get("prompt", "")
                  + _rework_extra(conn, r["task_id"]))
        items.append({
            "kind": "watchdog_rearm",
            "severity": "high",
            "session_id": r["session_id"],
            "binding_id": r["binding_id"],
            "attempt_id": r["attempt_id"],
            "task_id": r["task_id"],
            "task_title": r["title"],
            "backend": contract.get("backend", ""),
            "turn_idempotency_key": r["idempotency_key"],
            "turn_state": r["state"],
            "turn_sequence": r["turn_sequence"],
            "stale_since": _bjt(r["turn_updated"]),
            "permission_mode": "auto",
            "prompt": prompt,
        })
        if len(items) >= limit:
            break
    return items
