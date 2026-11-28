"""Recovery Policy Gate（ADR-RECOVERY-v1 §6 权限表定稿；开发单 RC-08）。

Recovery Controller 的动作裁决闸门：模型在 recovery_decisions 提出
proposed_action 后，本模块按 §6 权限表裁决 auto / confirm / approve_diff / deny，
并把裁决结果写回同一张投影表（approved_action / approval_type / status），
与 RC-04 的 events+投影三件套对齐：

- RECOVER_EXISTING_DELIVERY / RETRY_AFTER_BACKOFF / SWITCH_LANE / SWITCH_CLI
  = 人工确认（AWAITING_HUMAN + 确认卡走 inbox，Owner/app 批）；
- REVISE_CONTRACT = 人工批准（AWAITING_HUMAN + 合同 diff 卡，
  批准后走 contract_suggestions 既有采纳流程）；
- ESCALATE_HUMAN = 自动（策略层直接 approve（approval_type='auto'）+ 通知）；
- 直接合并 = 永不授权：任何 proposed 含 merge 一律 deny（POLICY_REJECTED）并告警。

fail-closed：策略配置缺失/解析失败 → 除 deny 外一律人工确认（绝不 auto）。
风险叠加：risk 达到阈值（可配，默认 high）时即使权限表允许 auto 也升级人工确认。
"""
from __future__ import annotations

import json
import os
from collections import namedtuple

from ledger.recovery_decisions import (
    ST_AWAITING_HUMAN, ST_POLICY_REJECTED, ST_PROPOSED,
    record_human_approval, record_policy_rejected, request_human_approval,
    transition, EVENT_HUMAN_APPROVED)

POLICY_VERSION = "recovery-policy-gate-v1"

# 裁决结果（权限表四值语义）
AUTO = "auto"                      # 策略层直接批准并通知
CONFIRM = "confirm"                # 人工确认（确认卡走 inbox）
APPROVE_DIFF = "approve_diff"      # 人工批准（合同 diff 卡走 inbox）
DENY = "deny"                      # 永不授权（POLICY_REJECTED + 告警）

# approval_type 写入投影的取值（与 RC-04 schema 注释对齐）
APPROVAL_TYPE = {
    AUTO: "auto",
    CONFIRM: "human_confirm",
    APPROVE_DIFF: "human_approve_diff",
    DENY: "none",
}

# ADR §6 权限表（定稿原文，禁止在代码外静默放宽）
ACTION_POLICY = {
    "RECOVER_EXISTING_DELIVERY": CONFIRM,
    "RETRY_AFTER_BACKOFF": CONFIRM,
    "SWITCH_LANE": CONFIRM,
    "SWITCH_CLI": CONFIRM,
    "REVISE_CONTRACT": APPROVE_DIFF,
    "ESCALATE_HUMAN": AUTO,
    "NO_ACTION": AUTO,           # 无动作可执行，裁决即终结
}

# 直接合并：任何 proposed 含 merge 一律永不授权（§6 原文，任何变体都拦）
MERGE_MARKER = "merge"

# 风险阈值叠加（可配）：达到阈值（含以上）的 auto 一律升级人工确认
RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
RISK_THRESHOLD_ENV = "RECOVERY_RISK_THRESHOLD"
DEFAULT_RISK_THRESHOLD = "high"

# 策略配置覆盖（JSON：{"actions": {...}, "risk_threshold": "..."}）
POLICY_ENV = "RECOVERY_POLICY_JSON"

Verdict = namedtuple("Verdict", "verdict approval_type reason status")


def load_policy() -> dict | None:
    """读策略配置（环境变量覆盖内置表）；缺失/解析失败返回 None → fail-closed。"""
    raw = os.environ.get(POLICY_ENV, "").strip()
    if not raw:
        return {"actions": dict(ACTION_POLICY),
                "risk_threshold": _risk_threshold()}
    try:
        cfg = json.loads(raw)
        actions = cfg.get("actions")
        if not isinstance(actions, dict):
            return None
        for k, v in actions.items():
            if k not in ACTION_POLICY or v not in (AUTO, CONFIRM,
                                                   APPROVE_DIFF, DENY):
                return None
        rt = cfg.get("risk_threshold", _risk_threshold())
        if rt not in RISK_ORDER:
            return None
        return {"actions": actions, "risk_threshold": rt}
    except (json.JSONDecodeError, TypeError, AttributeError):
        return None


def _risk_threshold() -> str:
    rt = os.environ.get(RISK_THRESHOLD_ENV, DEFAULT_RISK_THRESHOLD).strip().lower()
    return rt if rt in RISK_ORDER else DEFAULT_RISK_THRESHOLD


def _is_merge(proposed_action: str) -> bool:
    return MERGE_MARKER in proposed_action.strip().lower()


def risk_at_least(risk: str | None, threshold: str) -> bool:
    """risk 非法/缺失按 fail-closed 处理：视为已达阈值。"""
    level = RISK_ORDER.get((risk or "").strip().lower())
    return level is None or level >= RISK_ORDER[threshold]


_UNSET = object()


def decide(proposed_action: str, risk: str | None = None,
           policy=_UNSET) -> tuple[str, str]:
    """纯裁决：返回 (verdict, reason)。不碰数据库（单测权限矩阵用）。

    policy 未传 → load_policy()（env 覆盖内置表）；显式传 None 视为
    配置缺失。fail-closed 优先级：merge deny > 未知动作 deny
    > 策略缺失 confirm > 风险叠加升级 confirm > 权限表裁决。
    """
    action = (proposed_action or "").strip()
    if not action:
        return DENY, "empty_action"
    if _is_merge(action):
        return DENY, "merge_never_authorized"
    if policy is _UNSET:
        policy = load_policy()
    if policy is None:
        # fail-closed：策略缺失/解析失败 → 除 deny 外一律人工确认
        return CONFIRM, "policy_unavailable_fail_closed"
    if action not in ACTION_POLICY:
        return DENY, "unknown_action"
    rule = policy["actions"].get(action, CONFIRM)
    if rule == DENY:
        return DENY, f"policy_deny:{action}"
    if rule == AUTO and risk_at_least(risk, policy["risk_threshold"]):
        return CONFIRM, f"risk_escalation:{policy['risk_threshold']}"
    if rule == AUTO:
        return AUTO, "policy_auto"
    return rule, f"policy:{action}"


def evaluate(conn, decision_id: str, *, proposed_action: str,
             risk: str | None = None, policy: dict | None = None,
             expected_status: str = ST_PROPOSED,
             notify=None, alert=None, actor_id: str | None = None) -> Verdict:
    """裁决入口：纯裁决 + 裁决写回 recovery_decisions 投影（同事务）。

    - deny        → record_policy_rejected（POLICY_REJECTED，终态）+ 告警；
    - confirm     → request_human_approval（AWAITING_HUMAN）；
                    确认卡经 notify() 走 inbox，由 Owner/app 批；
    - approve_diff→ request_human_approval（AWAITING_HUMAN）+ 合同 diff 卡；
                    批准后走 contract_suggestions 既有采纳流程；
    - auto        → 策略层直接批准（approved_action=proposed，approval_type=
                    'auto'，PROPOSED→APPROVED）+ notify 通知。
    """
    verdict, reason = decide(proposed_action, risk,
                             policy if policy is not None else _UNSET)
    notify = notify or (lambda msg: None)
    alert = alert or notify

    if verdict == DENY:
        status = record_policy_rejected(
            conn, decision_id, reason=reason,
            policy_version=POLICY_VERSION, actor_type="policy_gate",
            actor_id=actor_id)
        alert(f"🚨 recovery policy deny: decision {decision_id[:8]} "
              f"proposed={proposed_action} reason={reason}")
    elif verdict == AUTO:
        # 策略层代 Owner 批准（ESCALATE_HUMAN 等自动项），PROPOSED→APPROVED
        status = transition(
            conn, decision_id, EVENT_HUMAN_APPROVED,
            expected_status=expected_status,
            patch={"approved_action": proposed_action,
                   "approval_type": APPROVAL_TYPE[AUTO],
                   "policy_version": POLICY_VERSION},
            payload={"approved_action": proposed_action,
                     "approval_type": APPROVAL_TYPE[AUTO],
                     "reason": reason},
            actor_type="policy_gate", actor_id=actor_id)
        notify(f"🤖 recovery auto: decision {decision_id[:8]} "
               f"{proposed_action}（approval_type=auto）")
    else:
        status = request_human_approval(
            conn, decision_id,
            patch={"policy_version": POLICY_VERSION},
            payload={"reason": reason, "risk": risk},
            actor_type="policy_gate", actor_id=actor_id)
        kind = ("合同 diff 批准" if verdict == APPROVE_DIFF else "人工确认")
        notify(f"🙋 recovery {kind}卡: decision {decision_id[:8]} "
               f"proposed={proposed_action} reason={reason}")

    return Verdict(verdict=verdict, approval_type=APPROVAL_TYPE[verdict],
                   reason=reason, status=status)


# ---------- inbox 卡（api.inbox 合并数据源） ----------
def inbox_recovery_cards(conn) -> list[dict]:
    """AWAITING_HUMAN 的决策 → 确认卡 / 合同 diff 卡（kind 独立，旧客户端跳过）。"""
    items = []
    for r in conn.execute(
            "SELECT rd.decision_id, rd.task_id, rd.attempt_id, rd.proposed_action,"
            " rd.risk, rd.policy_version, rd.created_at, t.title AS task_title"
            " FROM recovery_decisions rd"
            " LEFT JOIN tasks t ON t.task_id=rd.task_id"
            " WHERE rd.status=?", (ST_AWAITING_HUMAN,)):
        is_diff = r["proposed_action"] == "REVISE_CONTRACT"
        items.append({
            "kind": "recovery_contract_diff" if is_diff
                    else "recovery_confirmation",
            "severity": "high",
            "decision_id": r["decision_id"],
            "task_id": r["task_id"],
            "task_title": r["task_title"] or "",
            "attempt_id": r["attempt_id"] or "",
            "proposed_action": r["proposed_action"] or "",
            "risk": r["risk"] or "",
            "policy_version": r["policy_version"] or "",
            "created_at": r["created_at"],
        })
    return items
