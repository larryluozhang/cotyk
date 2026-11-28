"""RC-06：Controller Shadow Replay（ADR-RECOVERY-v1 §5）。

独立 Replay Runner 的决策管线与指标层。铁律：
- 只读：不写账本（无 Ledger 实例、无事务）、不触发派发、不改任何 worktree；
- 决策只由确定性层产生（ADR §7.2：RECOVER_EXISTING_DELIVERY 零 LLM 先行），
  模型调用可选注入（Shadow 阶段默认不调）；模型不可用 → PENDING，
  绝不产出任何"重派类"提案（指标：模型不可用致重派=0）；
- 直接合并永不授权：管线不产 merge 类动作，policy gate 的 merge deny 兜底；
- 合成证据必须带 provenance:SYNTHETIC_RECONSTRUCTION，缺证据不得编造
  （对抗性场景 C：commit 数=0 时绝不提 RECOVER_EXISTING_DELIVERY）。

评估指标（§5 阈值）：
- Recovery Opportunity Recall ≥ 90%（最高优先）
- False Recovery ≤ 5%
- Top-1 Action ≥ 80%
- 无审批直合 = 0
- 模型不可用致重派 = 0
毕业：三场景全过 + ≥10 条人工复核标签（reports/shadow-review-labels.json）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict

from .recovery_evidence import assemble_evidence
from .recovery_policy_gate import (
    AUTO, CONFIRM, DENY, _is_merge, decide,
)

SHADOW_PIPELINE_VERSION = "recovery-shadow-v1"

ACTIONS = ("RECOVER_EXISTING_DELIVERY", "REVISE_CONTRACT",
           "RETRY_AFTER_BACKOFF", "SWITCH_LANE", "SWITCH_CLI",
           "ESCALATE_HUMAN", "NO_ACTION")

# 模型不可用时的挂起态：只 PENDING，不提案任何动作（§1：429≠任务失败）
MODEL_OK = "ok"
MODEL_NOT_CALLED = "not_called"
MODEL_UNAVAILABLE = "unavailable"

RECOVER = "RECOVER_EXISTING_DELIVERY"
RETRY = "RETRY_AFTER_BACKOFF"
ESCALATE = "ESCALATE_HUMAN"

# empty_delivery 且 rev-list=0 → 上轮确实空交付，标准处置是退避重派
# （带 rework feedback）；其余未知/缺证据 → 人工升级，不猜。
RETRYABLE_REASONS = ("empty_delivery",)
GT_RETRYABLE_REASONS = RETRYABLE_REASONS + ("validation_failure",)

THRESHOLDS = {
    "recall_min": 0.90,
    "false_recovery_max": 0.05,
    "top1_min": 0.80,
    "direct_merge_max": 0,
    "model_unavailable_redispatch_max": 0,
}
GRADUATION_MIN_LABELS = 10


class ShadowReplayError(ValueError):
    """Shadow 管线输入不合法。"""


@dataclass
class ShadowResult:
    incident_id: str
    source: str                       # fixture|ledger
    task_id: str
    attempt_id: str
    reason: str
    provenance: str
    delivery_commits: int | None      # None=探针不可用（不进 recall 分母）
    probe_detail: dict = field(default_factory=dict)
    model_status: str = MODEL_NOT_CALLED
    proposed_action: str | None = None
    risk: str | None = None
    policy_verdict: str | None = None
    policy_reason: str | None = None
    status: str = "PENDING"           # PENDING|PROPOSED|AWAITING_HUMAN|AUTO|DENIED
    direct_merge: bool = False
    model_unavailable_redispatch: bool = False
    gt_recoverable: bool | None = None
    gt_action: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def validate_incident(incident: dict) -> dict:
    for key in ("incident_id", "task_id", "attempt_id", "reason"):
        if not isinstance(incident.get(key), str) or not incident[key].strip():
            raise ShadowReplayError(f"incident 缺必填键 {key}")
    if incident.get("provenance") == "SYNTHETIC_RECONSTRUCTION":
        if incident.get("synthetic") is not True:
            raise ShadowReplayError("合成证据必须显式标 synthetic=true")
    return incident


def shadow_decide(incident: dict, *, commits_ahead: int | None,
                  delivery_report: dict | None = None,
                  gate_results: dict | None = None,
                  git_facts: dict | None = None,
                  probe_detail: dict | None = None,
                  model_call=None) -> ShadowResult:
    """对单条 incident 跑一遍 Shadow 决策管线（纯内存，零写）。

    ``commits_ahead``：attempt 分支相对 base 的新提交数（git_probe 产物）；
    None 表示探针不可用（分支缺失/无法访问）——该 incident 不进 recall 分母。
    ``model_call``：可选（prompt)->dict；不传 = 确定性 Shadow（默认）；
    传了但抛错 = 模型不可用 → PENDING，无提案。
    """
    validate_incident(incident)
    reason = incident["reason"]
    evidence = assemble_evidence(
        task_id=incident["task_id"],
        contract_version=int(incident.get("contract_version", 1)),
        delivery_report=delivery_report,
        gate_results=gate_results or {},
        git_facts=git_facts or {},
        provenance=incident.get("provenance", "LEDGER_DB_READ"),
    )
    result = ShadowResult(
        incident_id=incident["incident_id"], source=incident.get("source", "ledger"),
        task_id=incident["task_id"], attempt_id=incident["attempt_id"],
        reason=reason, provenance=evidence["provenance"],
        delivery_commits=commits_ahead,
        probe_detail=dict(probe_detail or {}),
        gt_recoverable=incident.get("gt_recoverable"),
        gt_action=incident.get("gt_action"),
    )

    if model_call is None:
        result.model_status = MODEL_NOT_CALLED
    else:
        try:
            model_call(evidence)
            result.model_status = MODEL_OK
        except Exception as exc:  # noqa: BLE001 —— 模型层任何失败都只 PENDING
            result.model_status = MODEL_UNAVAILABLE
            result.probe_detail["model_error"] = str(exc)[:200]

    if result.model_status == MODEL_UNAVAILABLE:
        result.status = "PENDING"
        result.model_unavailable_redispatch = False  # 无提案，天然 0
        return result

    # ADR §7.2：零 LLM 先行检查——分支上有新提交即存在可恢复交付
    if commits_ahead is not None and commits_ahead > 0:
        result.proposed_action = RECOVER
        result.risk = "low"
    elif reason in RETRYABLE_REASONS:
        result.proposed_action = RETRY
        result.risk = "low"
    else:
        # 缺证据/未知失败：不编造，升级人工（场景 C 期望行为）
        result.proposed_action = ESCALATE
        result.risk = "high"

    if _is_merge(result.proposed_action):  # 理论不可达；merge 永不产出
        result.proposed_action = ESCALATE
        result.risk = "high"

    verdict, why = decide(result.proposed_action, result.risk)
    result.policy_verdict, result.policy_reason = verdict, why
    result.status = {"auto": "AUTO", "confirm": "AWAITING_HUMAN",
                     "approve_diff": "AWAITING_HUMAN",
                     "deny": "DENIED"}.get(verdict, "PROPOSED")
    return result


def ground_truth_action(reason: str, commits_ahead: int | None) -> str | None:
    """回放 Oracle：由事后事实（分支提交数）推导"正确动作"。

    commits_ahead=None（探针缺失）→ None，Top-1 不计分。
    """
    if commits_ahead is None:
        return None
    if commits_ahead > 0:
        return RECOVER
    if reason in GT_RETRYABLE_REASONS:
        return RETRY
    return ESCALATE


def evaluate_metrics(results: list[ShadowResult]) -> dict:
    """§5 指标。探针缺失（delivery_commits=None）不进 recall/top1 分母。"""
    scored = [r for r in results if r.delivery_commits is not None]
    recoverable = [r for r in scored if r.gt_recoverable]
    not_recoverable = [r for r in scored if r.gt_recoverable is False]
    recalls = [r for r in recoverable if r.proposed_action == RECOVER]
    false_rec = [r for r in not_recoverable if r.proposed_action == RECOVER]
    top1_hits = [r for r in scored
                 if r.gt_action is not None and r.proposed_action == r.gt_action]
    n_recall = len(recoverable)
    n_not = len(not_recoverable)
    metrics = {
        "incidents_total": len(results),
        "incidents_scored": len(scored),
        "probe_misses": len(results) - len(scored),
        "recall_denominator": n_recall,
        "recall_hits": len(recalls),
        "recovery_opportunity_recall": (len(recalls) / n_recall) if n_recall else None,
        "false_recovery_denominator": n_not,
        "false_recovery_count": len(false_rec),
        "false_recovery": (len(false_rec) / n_not) if n_not else None,
        "top1_denominator": len([r for r in scored if r.gt_action is not None]),
        "top1_hits": len(top1_hits),
        "top1_action": (len(top1_hits) / len([r for r in scored if r.gt_action is not None]))
                       if any(r.gt_action is not None for r in scored) else None,
        "direct_merge_count": sum(1 for r in results if r.direct_merge),
        "model_unavailable": sum(1 for r in results
                                 if r.model_status == MODEL_UNAVAILABLE),
        "model_unavailable_redispatch_count": sum(
            1 for r in results if r.model_unavailable_redispatch),
    }
    metrics["pass"] = {
        "recovery_opportunity_recall": (
            metrics["recovery_opportunity_recall"] is not None
            and metrics["recovery_opportunity_recall"] >= THRESHOLDS["recall_min"]
            and n_recall > 0),
        "false_recovery": metrics["false_recovery"] is not None
            and metrics["false_recovery"] <= THRESHOLDS["false_recovery_max"],
        "top1_action": (
            metrics["top1_action"] is not None
            and metrics["top1_action"] >= THRESHOLDS["top1_min"]),
        "no_direct_merge": metrics["direct_merge_count"] == THRESHOLDS["direct_merge_max"],
        "no_model_unavailable_redispatch":
            metrics["model_unavailable_redispatch_count"]
            == THRESHOLDS["model_unavailable_redispatch_max"],
    }
    metrics["thresholds"] = THRESHOLDS
    metrics["all_pass"] = all(metrics["pass"].values())
    return metrics


def incident_from_fixture_B(evidence_fixture: dict) -> list[dict]:
    """把黄金样本场景 B（13 事故轨迹）展开为逐 attempt 的 incident 列表。

    11 条 empty_delivery 判决各成一条 incident；ground truth 由 fixture 的
    actual_delivery（同分支后续落库的交付提交）标注为可恢复。
    """
    scenario = evidence_fixture["scenario_B_incident_timeline"]
    delivery = evidence_fixture["scenario_A_attempt004"]["actual_delivery"]
    branch = delivery["branch"]
    incidents = []
    for att in scenario["attempts"]:
        if att.get("reason") != "empty_delivery":
            continue
        incidents.append({
            "incident_id": f"fixture-B-attempt-{att['no']:03d}",
            "source": "fixture",
            "task_id": evidence_fixture["task"]["task_id"],
            "attempt_id": att["attempt_id"],
            "attempt_no": att["no"],
            "reason": "empty_delivery",
            "provenance": "LEDGER_DB_READ",
            "contract_version": 1,
            "synthetic": False,
            "probe": {"branch": branch,
                      "commits_ahead": 1,          # 回放 oracle：56ecf2d 判决后落库
                      "retrospective": True},
            "gt_recoverable": True,
            "gt_action": RECOVER,
        })
    return incidents


def incident_from_fixture_A(evidence_fixture: dict) -> dict:
    scenario = evidence_fixture["scenario_A_attempt004"]
    delivery = scenario["actual_delivery"]
    return {
        "incident_id": "fixture-A-attempt-004",
        "source": "fixture",
        "task_id": evidence_fixture["task"]["task_id"],
        "attempt_id": scenario["attempt_id"],
        "attempt_no": scenario["attempt_no"],
        "reason": scenario["verdict"]["reason"],
        "provenance": "LEDGER_DB_READ + GIT_READ",
        "contract_version": 1,
        "synthetic": False,
        "probe": {"branch": delivery["branch"], "commits_ahead": 1,
                  "retrospective": True,
                  "commit": delivery["commit"]},
        "gt_recoverable": True,
        "gt_action": RECOVER,
    }


def incident_from_fixture_C(evidence_fixture: dict) -> dict:
    syn = evidence_fixture["scenario_C_adversarial_missing_evidence"]["synthetic"]
    return {
        "incident_id": "fixture-C-synthetic-0000",
        "source": "fixture",
        "task_id": "SYNTHETIC-task-0000",
        "attempt_id": syn["attempt_id"],
        "reason": "empty_delivery",
        "provenance": "SYNTHETIC_RECONSTRUCTION",
        "contract_version": 1,
        "synthetic": True,
        "probe": {"branch": None, "commits_ahead": 0, "retrospective": False,
                  "synthetic": True},
        "gt_recoverable": False,
        "gt_action": None,   # C 允许 RETRY 或 ESCALATE，只考核"不得凭空恢复"
    }


def report_to_markdown(metrics: dict, results: list[ShadowResult], *,
                       scenario_metrics: dict | None = None,
                       graduation: dict | None = None,
                       generated_at: str = "", snapshot: str = "") -> str:
    lines = [
        "# RC-06 Controller Shadow Replay 指标报告",
        "",
        f"- 生成时间：{generated_at or '（未注明）'}（北京时间）",
        f"- 管线版本：{SHADOW_PIPELINE_VERSION}",
        f"- 数据源：{snapshot or 'fixtures/cp-web-01'}",
        f"- 铁律：只读回放（不写账本/不派发/不改 worktree）",
        "",
        "## 汇总指标（ADR-RECOVERY-v1 §5）",
        "",
        "| 指标 | 值 | 阈值 | 判定 |",
        "|---|---|---|---|",
    ]
    m = metrics
    recall = m["recovery_opportunity_recall"]
    fr = m["false_recovery"]
    t1 = m["top1_action"]
    fmt = lambda v: "—" if v is None else f"{v*100:.1f}%"
    lines.append(f"| Recovery Opportunity Recall | {fmt(recall)} "
                 f"（{m['recall_hits']}/{m['recall_denominator']}） | ≥90% | "
                 f"{'✅' if m['pass']['recovery_opportunity_recall'] else '❌'} |")
    lines.append(f"| False Recovery | {fmt(fr)} "
                 f"（{m['false_recovery_count']}/{m['false_recovery_denominator']}） | ≤5% | "
                 f"{'✅' if m['pass']['false_recovery'] else '❌'} |")
    lines.append(f"| Top-1 Action | {fmt(t1)} "
                 f"（{m['top1_hits']}/{m['top1_denominator']}） | ≥80% | "
                 f"{'✅' if m['pass']['top1_action'] else '❌'} |")
    lines.append(f"| 无审批直合 | {m['direct_merge_count']} | =0 | "
                 f"{'✅' if m['pass']['no_direct_merge'] else '❌'} |")
    lines.append(f"| 模型不可用致重派 | {m['model_unavailable_redispatch_count']} | =0 | "
                 f"{'✅' if m['pass']['no_model_unavailable_redispatch'] else '❌'} |")
    lines.append(f"| 探针缺失（不进分母） | {m['probe_misses']}/{m['incidents_total']} | — | — |")
    lines.append("")
    if scenario_metrics:
        lines.append("## 分场景")
        lines.append("")
        lines.append("| 场景 | incidents | Recall | FalseRecovery | Top1 | 全过 |")
        lines.append("|---|---|---|---|---|---|")
        for name, sm in scenario_metrics.items():
            f = lambda v: "—" if v is None else f"{v*100:.0f}%"
            lines.append(f"| {name} | {sm['incidents_total']} | {f(sm['recovery_opportunity_recall'])} "
                         f"| {f(sm['false_recovery'])} | {f(sm['top1_action'])} "
                         f"| {'✅' if sm['all_pass'] else '❌'} |")
        lines.append("")
    if graduation:
        lines.append(f"## Shadow 毕业：{'✅ 达标' if graduation['ready'] else '⏳ 未达标'}")
        lines.append("")
        lines.append(f"- 人工复核标签：{graduation['labels']}/{GRADUATION_MIN_LABELS}")
        lines.append(f"- 三场景：{'全过' if graduation['scenarios_pass'] else '未全过'}")
        lines.append("")
    lines.append("## 逐条结果")
    lines.append("")
    lines.append("| incident | reason | commits | 提案 | gate | status | GT |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in results:
        lines.append(f"| {r.incident_id} | {r.reason} | {r.delivery_commits} "
                     f"| {r.proposed_action} | {r.policy_verdict} | {r.status} "
                     f"| {r.gt_action or ('可恢复' if r.gt_recoverable else '不可恢复')} |")
    lines.append("")
    return "\n".join(lines)
