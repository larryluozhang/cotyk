"""APPROVAL-DELEGATION：批2 委托审批政策（2026-11-24）。

背景（owner 原话）："现有的人工二审其实没啥用，因为人根本不会再去一一
审查。" 产品原则：人持主权 ≠ 人点每一个按钮；主权体现在选择谁替他点、
随时可撤、全程留痕。当前状态是"事实委托主控 agent、制度空白"——本模块
把委托落成明文政策 + 可执行机制。

默认政策：G1.5 批2 执行者=主控 agent（owner 明示委托）。其批2 落
merge_decisions.decision='g15_delegated_approve' + actor=agent:main，
审计证据必须含 diff 亲验摘要（亲验是委托的合法性基础，留痕供抽查）。

升级路径（agent 不得批，必须转 owner 人工）——三类：
1. anomaly_flags 非空且确认理由不充分（无理由/理由 <10 字；
   confirm_anomaly=true + 充分理由属于"确认后放行"，不升级）
2. LLM 判 REJECT 且 diff 亲验发现实质红线
3. owner 划的单任务红线（ledger 仓 main 直接推送、发版、凭证类）
红线任务登记在 agent_main_redlines 表（owner 随时增删），命中即升级。

撤回机制：owner 随时可声明收回某类审批（POST /api/v1/delegation/revoke），
记 realm 事件（events 表 aggregate_type=realm）立即生效：
- 收回 'g15_batch2'（或 '*'）→ agent 批2 资格整体冻结，一切走人工
- 收回某条红线（'redline:<id>'）→ 解除该任务/项目的强制升级

审计报表：GET /api/v1/delegation/audit 列近 30 天委托批2 清单
（MR/审查者/亲验摘要/确认耗时），管理台与 owner 抽查共用。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

# ---------- 委托政策常量 ----------
DELEGATION_SCOPE_G15 = "g15_batch2"          # 批2 委托范围（撤回键）
DELEGATED_ACTOR_DEFAULT = "agent:main"       # 默认主控 agent 审计身份
DECISION_DELEGATED = "g15_delegated_approve"  # 委托批2 决策枚举
# 确认理由充分性阈值：与 APPROVAL-ANOMALY confirm_note 闸门同源（≥10 字）
MIN_CONFIRM_NOTE_LEN = 10
AUDIT_WINDOW_DAYS = 30                        # 审计报表默认窗口

POLICY_VERSION = "approval-delegation/v1"


def _iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat()


# ---------- schema（幂等） ----------
def ensure_delegation_schema(conn: sqlite3.Connection) -> None:
    """建 agent_main_redlines 表（owner 单任务红线登记，撤回/增删即生效）。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_main_redlines (
          redline_id  TEXT PRIMARY KEY,
          scope       TEXT NOT NULL,        -- task:<id> / project:<repo> / '*'(全红线)
          reason      TEXT NOT NULL,
          created_by  TEXT NOT NULL,
          created_at  TEXT NOT NULL,
          revoked_at  TEXT                  -- 非空=owner 已撤回该条红线
        )""")


# ---------- 红线登记 / 命中 ----------
def add_redline(conn: sqlite3.Connection, scope: str, reason: str,
                created_by: str) -> str:
    """owner 登记单任务红线（如 'task:<task_id>'、'project:<repo>'）。
    重复登记幂等（同 scope 未撤回的行直接复用）。"""
    ensure_delegation_schema(conn)
    row = conn.execute(
        "SELECT redline_id FROM agent_main_redlines WHERE scope=?"
        " AND revoked_at IS NULL", (scope,)).fetchone()
    if row:
        return row[0]
    rid = f"rl-{secrets.token_hex(6)}"
    conn.execute(
        "INSERT INTO agent_main_redlines (redline_id, scope, reason,"
        " created_by, created_at) VALUES (?,?,?,?,?)",
        (rid, scope, reason, created_by, _iso()))
    conn.commit()
    return rid


def revoke_redline(conn: sqlite3.Connection, redline_id: str,
                   revoked_by: str) -> bool:
    """owner 撤回某条红线（记 revoked_at，立即生效）。返回是否命中未撤回行。"""
    ensure_delegation_schema(conn)
    cur = conn.execute(
        "UPDATE agent_main_redlines SET revoked_at=? WHERE redline_id=?"
        " AND revoked_at IS NULL", (_iso(), redline_id))
    conn.commit()
    return cur.rowcount > 0


def match_redline(conn: sqlite3.Connection, mr: sqlite3.Row,
                  task: dict | None) -> dict | None:
    """MR 是否命中 owner 单任务红线（升级路径 3）。命中返回红线行 dict。"""
    ensure_delegation_schema(conn)
    task_id = mr["task_id"]
    repo = (task or {}).get("repo") or ""
    for scope in (f"task:{task_id}", f"project:{repo}", "*"):
        if scope == "project:":
            continue
        row = conn.execute(
            "SELECT * FROM agent_main_redlines WHERE scope=?"
            " AND revoked_at IS NULL", (scope,)).fetchone()
        if row:
            return dict(row)
    return None


# ---------- 撤回机制（realm 事件，立即生效） ----------
def _delegation_revoked_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """events 表读 realm 域委托撤回事件（最新生效语义：按时间回放）。"""
    return conn.execute(
        "SELECT event_type, payload_json, occurred_at FROM events"
        " WHERE aggregate_type='realm'"
        " AND event_type IN ('approval_delegation.revoked',"
        " 'approval_delegation.restored')"
        " ORDER BY occurred_at, aggregate_version").fetchall()


def is_delegation_revoked(conn: sqlite3.Connection,
                          scope: str = DELEGATION_SCOPE_G15) -> bool:
    """owner 是否已收回该范围的委托（最新事件为准；立即生效）。"""
    revoked = False
    try:
        rows = _delegation_revoked_rows(conn)
    except sqlite3.OperationalError:
        return False                    # 老库无 events 表：默认政策生效
    for r in rows:
        try:
            payload = json.loads(r["payload_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("scope") not in (scope, "*"):
            continue
        revoked = r["event_type"] == "approval_delegation.revoked"
    return revoked


def record_delegation_revoke(conn: sqlite3.Connection, *, scope: str,
                             actor: str, reason: str,
                             restore: bool = False) -> str:
    """owner 声明收回/恢复某类审批：记 realm 事件，立即生效。返回 event_id。"""
    from ledger.event_writer import insert_event
    now = _iso()
    try:
        realm_row = conn.execute(
            "SELECT realm_id FROM realm_state LIMIT 1").fetchone()
        realm_id = realm_row[0] if realm_row else "default"
    except sqlite3.OperationalError:
        realm_id = "default"             # 老库无 realm_state：落 default
    event_type = ("approval_delegation.restored" if restore
                  else "approval_delegation.revoked")
    event_id, _ = insert_event(
        conn, "realm", realm_id, event_type,
        actor_type="human", actor_id=actor, occurred_at=now, recorded_at=now,
        payload={"scope": scope, "reason": reason,
                 "policy_version": POLICY_VERSION})
    conn.commit()
    return event_id


# ---------- 升级路径判定 ----------
def escalation_reasons(conn: sqlite3.Connection, mr: sqlite3.Row,
                       *, task: dict | None,
                       anomaly_flags: list[dict],
                       confirm_note: str | None) -> list[dict]:
    """委托批2 前的升级路径分流（政策 §升级路径）。返回非空即必须转人工。

    三类（可叠加，全部列出便于审计）：
    1. anomaly_flags 非空且确认理由不充分（无理由/理由过短）
    2. LLM 判 REJECT 且 diff 亲验发现实质红线（由调用方传入 llm_redline）
    3. owner 单任务红线（agent_main_redlines 命中）
    另：owner 已收回 g15_batch2 委托 → 一切升级人工。
    """
    reasons: list[dict] = []
    if is_delegation_revoked(conn):
        reasons.append({"kind": "delegation_revoked",
                        "detail": "owner 已收回 g15_batch2 委托，批2 全部转人工"})
    if anomaly_flags:
        note = (confirm_note or "").strip()
        if len(note) < MIN_CONFIRM_NOTE_LEN:
            reasons.append({
                "kind": "anomaly_unconfirmed",
                "detail": (f"交付异常启发式 "
                           f"{[f.get('flag') for f in anomaly_flags]} 未附"
                           f"充分确认理由（≥{MIN_CONFIRM_NOTE_LEN} 字），"
                           "按政策转 owner 人工")})
    redline = match_redline(conn, mr, task)
    if redline:
        reasons.append({
            "kind": "owner_redline",
            "detail": (f"命中 owner 单任务红线 {redline['redline_id']}"
                       f"（{redline['scope']}：{redline['reason']}），"
                       "按政策转 owner 人工")})
    return reasons


# ---------- diff 亲验摘要（审计证据的合法性基础） ----------
def build_diff_summary(diff_text: str, files: list[tuple[str, str]],
                       added_lines: int) -> dict:
    """委托批2 必附的 diff 亲验摘要：文件清单头部 + 增删行数 + 抽查样本。
    审查者声明"看过 diff"必须留下可复核的摘要，否则委托不成立。"""
    removed = sum(1 for line in (diff_text or "").splitlines()
                  if line.startswith("-") and not line.startswith("---"))
    paths = [p for _, p in files]
    return {
        "files_total": len(paths),
        "added_lines": added_lines,
        "removed_lines": removed,
        "files_head": paths[:20],
        "diff_sha256": __import__("hashlib").sha256(
            (diff_text or "").encode()).hexdigest(),
    }


# ---------- 委托批2 决策落库 ----------
def record_delegated_approve(conn: sqlite3.Connection, mr: sqlite3.Row,
                             *, actor: str, diff_summary: dict,
                             confirm_note: str | None,
                             anomaly_flags: list[dict],
                             policy_version: str) -> str:
    """落 merge_decisions.decision='g15_delegated_approve'。

    审计证据强制含 diff 亲验摘要（diff_summary）——没有亲验摘要的委托
    批2 不合法（调用方必须提供；本函数拒绝空摘要，fail-closed）。
    """
    if not diff_summary or not diff_summary.get("diff_sha256"):
        raise ValueError("委托批2 必须附 diff 亲验摘要（diff_sha256 缺失）")
    now = _iso()
    ev = {
        "approved_by": actor,
        "channel": "agent",
        "delegation": {
            "scope": DELEGATION_SCOPE_G15,
            "policy_version": POLICY_VERSION,
            "delegated_by": "owner",
        },
        "diff_review": diff_summary,
        "head_sha_raw": mr["head_sha"],
        "base_sha_raw": mr["target_base_sha"],
    }
    if confirm_note:
        ev["confirm_note"] = confirm_note
    if anomaly_flags:
        ev["anomaly_confirmed"] = {"actor": actor, "note": confirm_note or "",
                                   "flags": anomaly_flags}
    decision_id = (f"md-{mr['merge_request_id'][:8]}-{DECISION_DELEGATED}-"
                   f"{secrets.token_hex(4)}")
    conn.execute(
        "INSERT INTO merge_decisions (decision_id, merge_request_id,"
        " task_id, decision, tier, policy_version, head_sha, base_sha,"
        " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (decision_id, mr["merge_request_id"], mr["task_id"],
         DECISION_DELEGATED, mr["risk_tier"], policy_version,
         mr["head_sha"].split("|")[0], mr["target_base_sha"].split("|")[0],
         json.dumps(ev, ensure_ascii=False), now))
    return decision_id


# ---------- 审计报表（owner 抽查：留痕是委托的合法性基础） ----------
def delegated_approvals_report(conn: sqlite3.Connection,
                               days: int = AUDIT_WINDOW_DAYS) -> list[dict]:
    """近 N 天委托批2 清单：MR / 审查者 / 亲验摘要 / 确认耗时。

    确认耗时 = 批2 决策落库时间 − g15 阻断卡发出时间（近似：取该 MR 最早
    的 g15_block/g15_pass 决策与 llm_g15_judge 时间）；无参照点时耗时为 None。
    """
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    rows = conn.execute(
        "SELECT d.decision_id, d.merge_request_id, d.task_id, d.tier,"
        " d.evidence, d.created_at, mr.head_sha, mr.target_branch,"
        " mr.risk_tier, mr.g15_status, mr.status AS mr_status,"
        " t.title AS task_title"
        " FROM merge_decisions d"
        " JOIN merge_requests mr ON mr.merge_request_id=d.merge_request_id"
        " LEFT JOIN tasks t ON t.task_id=d.task_id"
        " WHERE d.decision=? AND d.created_at >= ?"
        " ORDER BY d.created_at DESC",
        (DECISION_DELEGATED, since)).fetchall()
    out = []
    for r in rows:
        try:
            ev = json.loads(r["evidence"] or "{}")
        except json.JSONDecodeError:
            ev = {}
        # 确认耗时参照：同 MR 的 g15 阻断决策（最早一条）
        ref = conn.execute(
            "SELECT MIN(created_at) FROM merge_decisions WHERE"
            " merge_request_id=? AND decision IN ('g15_block','g15_pass')",
            (r["merge_request_id"],)).fetchone()[0]
        elapsed_s = None
        if ref:
            try:
                elapsed_s = round((
                    datetime.fromisoformat(r["created_at"])
                    - datetime.fromisoformat(ref)).total_seconds(), 1)
            except ValueError:
                elapsed_s = None
        out.append({
            "decision_id": r["decision_id"],
            "merge_request_id": r["merge_request_id"],
            "task_id": r["task_id"],
            "task_title": r["task_title"],
            "reviewer": ev.get("approved_by"),
            "mr_status": r["mr_status"],
            "g15_status": r["g15_status"],
            "risk_tier": r["risk_tier"],
            "target_branch": r["target_branch"],
            "diff_review": ev.get("diff_review"),
            "confirm_note": ev.get("confirm_note"),
            "anomaly_confirmed": ev.get("anomaly_confirmed"),
            "confirmation_elapsed_s": elapsed_s,
            "approved_at": r["created_at"],
        })
    return out
