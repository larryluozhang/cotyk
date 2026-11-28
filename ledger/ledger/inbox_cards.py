"""Owner Inbox 卡投影辅助：任务终态过滤统一出口 + 中间态可见性卡。

背景（2026-11-26/27 一周四次静默中间态实证）：
- native-resume-01：attempt 撞死线 lost 后任务挂 running ~5h 零卡；
- disp-8cb56fbb：MR merge_conflict 挂一天，blocked_task 卡只投
  status=blocked 的任务，merge_conflict 的 MR 对应任务仍 awaiting_merge；
- c0a5729f：lost attempt 占复用窗口，任务 pending 永久空转零日志；
- f7b06c6d：任务已 merged 历史 lost attempt 仍投"失联"卡。

设计：
- 任务终态过滤统一走 sql_task_not_terminal / task_is_terminal /
  TERMINAL_TASK_STATES，新卡种禁止再各自手写状态列表
  （forced_rejection/quarantine/lost_attempt 已各打过一次补丁）；
- merge_conflict 卡：MR 卡 merge_conflict 且任务非终态 → high，
  附 decision_record 核验失败原因与建议动作；
- 等待重派卡：任务 running/dispatched 且最新 attempt 为终态
  （stale/lost/failed/cancelled 族）超过 grace → medium，
  重派成功（attempt 复活/新建非终态）或任务转态自然消卡。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

# 任务终态唯一来源（与 api.py 既有投影补丁口径一致）。
# 注意：session_blocks/quarantine 历史投影行的旧过滤未含 superseded，
# 收口到本常量后一并过滤（终态任务的历史行不出卡，语义一致）。
TERMINAL_TASK_STATES = ("cancelled", "merged", "completed", "superseded")

# 等待重派卡认的"死 attempt"终态：与 session_policy.ATTEMPT_TERMINAL_STATES
# 对齐（cancelled_with_recovery_required 同属终态尸体，一并算死）。
DEAD_ATTEMPT_STATES = ("stale", "lost", "failed", "cancelled",
                       "cancelled_with_recovery_required")

# 真空期诊断卡 severity 口径
MERGE_CONFLICT_SEVERITY = "high"
REDISPATCH_WAIT_SEVERITY = "medium"

# 等待重派建议动作（按死因归类，卡片直接可读）
_REDISPATCH_ACTIONS = {
    "attempt_timeout": "等待下一轮 tick 自动重派（超时死亡的会话不可续，"
                       "复用前探测会话活性，死会话自动转 stale 走新建）",
    "attempt_silent": "等待下一轮 tick 自动重派（静默超时已按 FIX-40 判死；"
                      "若反复出现请查桥/工人存活）",
    "attempt_orphan": "等待下一轮 tick 自动重派（孤儿 attempt 已回收）",
    "attempts_exhausted": "attempt 达上限转人工：提高 max_attempts 或人工处置",
}
_DEFAULT_REDISPATCH_ACTION = ("等待下一轮 tick 自动重派；若超过 2 个 tick 周期"
                              "仍无新 attempt，请人工核查派单链路"
                              "（breaker/hold/会话绑定）")

# merge_conflict 建议动作（合同既定话术）
MERGE_CONFLICT_ACTION = ("head 可达性核查 + 翻回 approved 重试，"
                         "或 owner 直合 SOP（本地 merge 后推 origin）")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def task_is_terminal(status: str | None) -> bool:
    """单任务终态判定（Python 侧，与 SQL 过滤同一常量来源）。"""
    return (status or "") in TERMINAL_TASK_STATES


def sql_task_not_terminal(alias: str = "t") -> str:
    """SQL 片段：任务非终态过滤（alias 为 tasks 表别名）。

    统一出口——新卡种一律用本片段，禁止再手写
    NOT IN ('cancelled','merged','completed','superseded') 各自补丁。
    """
    states = ",".join(f"'{s}'" for s in TERMINAL_TASK_STATES)
    return f"{alias}.status NOT IN ({states})"


def merge_conflict_cards(conn) -> list[dict]:
    """merge_conflict 卡：MR 卡 merge_conflict 且任务非终态 → high。

    卡片含 mrid/task/冲突详情（merge_decisions 最近一次核验失败原因）/
    建议动作。任务转终态（merged/cancelled 等）或 MR 被重验解除
    （回 approved/open）自动消卡。
    """
    cards = []
    for r in conn.execute(
            "SELECT mr.merge_request_id, mr.task_id, mr.head_sha,"
            " mr.target_branch, mr.updated_at, t.title AS task_title"
            " FROM merge_requests mr"
            " JOIN tasks t ON t.task_id=mr.task_id"
            " WHERE mr.status='merge_conflict' AND "
            + sql_task_not_terminal("t")
            + " ORDER BY mr.updated_at"):
        detail = _merge_conflict_detail(conn, r["merge_request_id"])
        cards.append({
            "kind": "merge_conflict",
            "severity": MERGE_CONFLICT_SEVERITY,
            "merge_request_id": r["merge_request_id"],
            "mr_prefix": r["merge_request_id"][:8],
            "task_id": r["task_id"],
            "task_title": r["task_title"],
            "head_sha": r["head_sha"],
            "target_branch": r["target_branch"],
            "conflict_detail": detail,
            "suggested_action": MERGE_CONFLICT_ACTION,
            "updated_at": r["updated_at"],
        })
    return cards


def _merge_conflict_detail(conn, merge_request_id: str) -> str:
    """冲突详情：merge_decisions 最近一次失败核验的 reason + 输出尾部。"""
    try:
        r = conn.execute(
            "SELECT decision, evidence FROM merge_decisions"
            " WHERE merge_request_id=? AND decision != 'merge'"
            " ORDER BY created_at DESC LIMIT 1",
            (merge_request_id,)).fetchone()
    except Exception:
        return ""           # 老库无 merge_decisions 表：详情留空不致命
    if not r:
        return ""
    reason = r["decision"] or ""
    tail = ""
    try:
        ev = json.loads(r["evidence"] or "{}")
        if isinstance(ev, dict):
            tail = (ev.get("output_tail") or "")[-300:]
    except (json.JSONDecodeError, TypeError):
        pass
    return f"{reason}: {tail}".strip(": ") if tail else reason


def redispatch_wait_cards(conn, *, grace_seconds: float,
                          now: datetime | None = None) -> list[dict]:
    """等待重派卡：任务 running/dispatched 且最新 attempt 为终态超 grace → medium。

    消卡路径（无需显式清除，投影随源数据自然消失）：
    - 重派成功：_dispatch 复活/新建 attempt（最新 attempt 回非终态）；
    - 任务转态：blocked/reviewing/终态等（不再命中 running/dispatched）；
    - attempt 判死后 1 个 tick 周期内（grace 窗口）不出卡，防与
      monitor 判死→retry 重派的正常间隙抢跑。
    """
    now = now or datetime.now(timezone.utc)
    cards = []
    placeholders = ",".join("?" for _ in DEAD_ATTEMPT_STATES)
    rows = conn.execute(
        "SELECT t.task_id, t.title AS task_title, t.status AS task_status,"
        " a.attempt_id, a.attempt_no, a.status AS attempt_status,"
        " a.exit_reason, a.updated_at AS attempt_updated_at"
        " FROM tasks t"
        " JOIN attempts a ON a.attempt_id ="
        "   (SELECT a2.attempt_id FROM attempts a2"
        "    WHERE a2.task_id=t.task_id ORDER BY a2.attempt_no DESC LIMIT 1)"
        " WHERE t.status IN ('running','dispatched')"
        f" AND a.status IN ({placeholders})"
        " ORDER BY a.updated_at", DEAD_ATTEMPT_STATES).fetchall()
    for r in rows:
        age = _age_seconds(r["attempt_updated_at"], now)
        if age is None or age < grace_seconds:
            continue                      # grace 窗口内：正常重派间隙，不出卡
        cause = _death_cause(r["exit_reason"])
        cards.append({
            "kind": "redispatch_wait",
            "severity": REDISPATCH_WAIT_SEVERITY,
            "task_id": r["task_id"],
            "task_title": r["task_title"],
            "task_status": r["task_status"],
            "attempt_id": r["attempt_id"],
            "attempt_no": r["attempt_no"],
            "dead_attempt_status": r["attempt_status"],
            "death_cause": cause,
            "dead_since": r["attempt_updated_at"],
            "dead_seconds": round(age, 1),
            "expected_redispatch": "下一轮 tick（tick 周期约 20s；"
                                   "若已远超仍未重派请按建议动作核查）",
            "suggested_action": _REDISPATCH_ACTIONS.get(
                cause, _DEFAULT_REDISPATCH_ACTION),
        })
    return cards


def _death_cause(exit_reason: str | None) -> str:
    """死因：exit_reason 的 reason_code 段（'attempt_timeout: ...' → attempt_timeout）。"""
    if not exit_reason:
        return "unknown"
    return exit_reason.split(":", 1)[0].strip() or "unknown"


def _age_seconds(iso_ts: str | None, now: datetime) -> float | None:
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(iso_ts)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).total_seconds()
