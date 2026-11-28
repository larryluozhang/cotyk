"""RC-10：Limited Auto 低风险自动（ADR-RECOVERY-v1 阶段三）。

Shadow 毕业（RC-06 三场景全过 + ≥10 人工复核标签）后，四类低风险动作
在 risk=low 时由策略层直接批准（approval_type='auto'）并执行，带三护栏：

- 环境退避：RETRY_AFTER_BACKOFF 仅限可重试失败类（环境/配额/模型不可用），
  且每任务自动退避重试次数封顶（超出转人工确认）；执行层既有 backoff_delay
  兜底 hold_until，本层不再重复实现退避；
- 交付保全：RECOVER_EXISTING_DELIVERY 自动放行要求证据里有现存交付
  （git commits_ahead>0 或 delivery_report 带分支/commit）——没有交付可保
  全时绝不自动"恢复"，转人工确认；
- 有限换道：SWITCH_LANE 每任务自动换道次数封顶（默认 2），超出转人工
  确认；SWITCH_CLI 与高风险（risk≠low）一律人工；直接合并永不授权。

fail-closed 原则同 RC-08：毕业标记缺失/不可解析/开关未启用 → 一律回落
Assisted 人工确认，绝不自动。每个自动批准都经 transition 落
EVENT_HUMAN_APPROVED 事件（actor_type='limited_auto'，policy_version 随行），
可被 replay_decisions 回放审计。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from ledger.recovery_decisions import ST_PROPOSED, transition, EVENT_HUMAN_APPROVED

LIMITED_AUTO_VERSION = "recovery-limited-auto-v1"

# 总开关（默认关：未经 Owner 显式启用绝不自动）
LIMITED_AUTO_ENV = "RECOVERY_LIMITED_AUTO"
LIMITED_AUTO_ON = {"1", "true", "yes", "on"}

# 毕业报告（RC-06 回放产物；graduation.ready=True 即毕业）
GRADUATION_REPORT_ENV = "RECOVERY_GRADUATION_REPORT"
GRADUATION_REPORT_DEFAULT = Path(__file__).resolve().parent.parent / "reports" \
    / "recovery-shadow-report.json"

# 自动放行动作白名单（SWITCH_CLI 永不自动；REVISE_CONTRACT 仍 diff 批准）
LIMITED_AUTO_ACTIONS = ("RECOVER_EXISTING_DELIVERY", "RETRY_AFTER_BACKOFF",
                        "SWITCH_LANE")

# 环境退避：可自动重试的失败类（与 Shadow 回放 RETRYABLE 口径一致）
AUTO_RETRYABLE_REASONS = ("empty_delivery", "validation_failure",
                          "model_unavailable", "bridge_unavailable",
                          "quota_exhausted", "provider_unavailable")

# 退避重试封顶（环境退避护栏）：每任务自动 RETRY 执行数上限
RETRY_AUTO_MAX = 2
# 有限换道封顶：每任务自动 SWITCH_LANE 执行数上限
SWITCH_LANE_AUTO_MAX = 2


class GraduationUnavailable(RuntimeError):
    """毕业报告缺失/不可解析/未达标 → fail-closed，不自动。"""


def limited_auto_enabled() -> bool:
    return os.environ.get(LIMITED_AUTO_ENV, "").strip().lower() \
        in LIMITED_AUTO_ON


def check_graduation(report_path: str | Path | None = None) -> dict:
    """读毕业报告，返回 {ready, scenarios_pass, labels, labels_required}。

    报告缺失/不可解析/未达标一律 ready=False（fail-closed），绝不抛出影响
    分诊主链——Limited Auto 只是 Assisted 的可选增强。
    """
    path = Path(report_path or os.environ.get(GRADUATION_REPORT_ENV,
                                              GRADUATION_REPORT_DEFAULT))
    try:
        data = json.loads(path.read_text())
        grad = data["graduation"]
        ready = bool(grad.get("ready")) and bool(grad.get("scenarios_pass"))
        return {"ready": ready,
                "scenarios_pass": bool(grad.get("scenarios_pass")),
                "labels": int(grad.get("labels", 0)),
                "labels_required": int(grad.get("labels_required", 0))}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"ready": False, "scenarios_pass": False, "labels": 0,
                "labels_required": 0}


def _executed_count(conn, task_id: str, action: str) -> int:
    """某任务已自动批准并执行的动作计数（护栏封顶依据；只看 auto 通道）。"""
    return conn.execute(
        "SELECT COUNT(*) c FROM recovery_decisions WHERE task_id=?"
        " AND approved_action=? AND approval_type='auto' AND status IN"
        " ('APPROVED','EXECUTING','EXECUTED')", (task_id, action)
    ).fetchone()["c"]


def _delivery_present(evidence: dict) -> bool:
    """交付保全护栏：证据中是否存在现存交付可供恢复。"""
    git = evidence.get("git") if isinstance(evidence, dict) else None
    if isinstance(git, dict) and git.get("commits_ahead"):
        try:
            if int(git["commits_ahead"]) > 0:
                return True
        except (TypeError, ValueError):
            pass
    report = evidence.get("delivery_report") if isinstance(evidence, dict) \
        else None
    if isinstance(report, dict) and (report.get("branch") or report.get("commit")):
        return True
    if isinstance(evidence.get("probe"), dict):
        try:
            if int(evidence["probe"].get("commits_ahead") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _failure_reason(evidence: dict) -> str:
    for key in ("failure_class", "reason", "failure_reason"):
        v = (evidence or {}).get(key)
        if isinstance(v, str):
            return v.strip().lower()
    return ""


def guardrail_reason(conn, task_id: str, proposed_action: str,
                     evidence: dict) -> str | None:
    """三护栏逐项校验；返回通过原因（审计用）或 None（不通过 → 人工）。"""
    if proposed_action == "RECOVER_EXISTING_DELIVERY":
        if not _delivery_present(evidence):
            return None
        return "delivery_preserved:existing_delivery_in_evidence"
    if proposed_action == "RETRY_AFTER_BACKOFF":
        if _failure_reason(evidence) not in AUTO_RETRYABLE_REASONS:
            return None
        if _executed_count(conn, task_id, "RETRY_AFTER_BACKOFF") >= RETRY_AUTO_MAX:
            return None
        return f"env_backoff:retryable_and_within_cap({RETRY_AUTO_MAX})"
    if proposed_action == "SWITCH_LANE":
        if _executed_count(conn, task_id, "SWITCH_LANE") >= SWITCH_LANE_AUTO_MAX:
            return None
        return f"lane_switch_within_cap({SWITCH_LANE_AUTO_MAX})"
    return None


def decide_limited_auto(conn, *, proposed_action: str, risk: str | None,
                        evidence: dict, task_id: str) -> tuple[str, str] | None:
    """Limited Auto 纯裁决（不写库）：返回 ("auto", reason) 或 None。

    None 表示不适用（开关关/未毕业/动作不在白名单/risk≠low/护栏不通过），
    调用方回落 RC-08 Assisted 权限闸；SWITCH_CLI 与高风险永远 None。
    """
    if not limited_auto_enabled() or not check_graduation()["ready"]:
        return None
    if proposed_action not in LIMITED_AUTO_ACTIONS:
        return None
    if (risk or "").strip().lower() != "low":
        return None  # 高风险仍人工（§6：低风险自动只覆盖 risk=low）
    reason = guardrail_reason(conn, task_id, proposed_action, evidence)
    if reason is None:
        return None
    return "auto", reason


def approve_limited_auto(conn, decision_id: str, *, proposed_action: str,
                         reason: str, actor_id: str | None = None) -> str:
    """策略层自动批准：PROPOSED→APPROVED（approval_type='auto'），全审计。

    走 EVENT_HUMAN_APPROVED 事件（与 RC-08 auto 同通道），actor_type=
    'limited_auto'、policy_version 随行，events 可回放审计。
    """
    return transition(
        conn, decision_id, EVENT_HUMAN_APPROVED,
        expected_status=ST_PROPOSED,
        patch={"approved_action": proposed_action,
               "approval_type": "auto",
               "policy_version": LIMITED_AUTO_VERSION},
        payload={"approved_action": proposed_action, "approval_type": "auto",
                 "reason": f"limited_auto:{reason}"},
        actor_type="limited_auto", actor_id=actor_id)
