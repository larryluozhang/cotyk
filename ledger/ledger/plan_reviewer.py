"""LLM 异源计划评审（shadow 模式）：模型经 ModelProvider 路由（ledger/config/model_routes.json）.

与 ledger/plan_gate.py（确定性硬门禁 H0-H6）互补：plan_gate 查事实，
本模块查判断。评审只写 plan_validations，不阻断、不改 plan/tasks 状态。

链路：规划器=Kimi Code、执行器=codex、Reviewer=claude，三方互异。
LLM 调用必须走 curl 子进程（本网关对 urllib 稳定 502，禁止 urllib），
由 ledger/model_provider.py 统一封装。
"""

import datetime
import json
import uuid

from ledger.model_provider import complete_for_purpose

VALIDATOR_TYPE = "llm_reviewer"
VALIDATOR_VERSION = "plan-review-v1"

REVIEW_RUBRIC_V1 = """你是 task-ledger 的计划评审员（Reviewer），审查的对象是一份「计划」本身——没有代码、没有 diff，评审发生在任何任务创建之前。

【异源原则】你与规划器（Kimi Code）、执行器（codex）互不相同，独立判断，不要假定计划是正确的。

【输入】用户目标 objective + 计划 JSON + 资源注册表摘要（可用主机/后端/仓库）。

【十问审查清单】
拆前六问（该不该拆）：
1. 交付物是独立成果且数量≥2 吗？
2. 存在真实的并行执行空间吗？
3. 各部分能指定独立的 Owner 吗？
4. 各部分之间有稳定接口吗？
5. 拆分会降低（而非放大）冲突风险吗？
6. 并行收益大于协调成本吗？
拆后四问（拆得好不好）：
7. 有无不该单独成阶段的微型任务？
8. 有无遗漏的阶段间依赖？
9. 每个 stage 有独立可验证的完成合同吗？
10. 全部 stage 完成后，原始目标就达成了吗（含集成/收尾责任）？

【gate 映射】
- P0 目标覆盖（第 10 问）
- P1 拆分合理性（第 1-6 问）
- P2 依赖完整性（第 8 问）
- P3 资源可行性（对照资源注册表：主机/后端/仓库是否可用）
- P4 验收完整性（第 9 问）
- P5 成本合理性（第 7 问及协调开销）

【输出合同】只输出一个严格 JSON 对象，不要任何其他文字，不要 markdown 围栏：
{
  "verdict": "pass" | "warning" | "reject",
  "summary": "一句话总评",
  "findings": [
    {
      "code": "稳定蛇形常量，如 MISSING_INTEGRATION_STAGE / OVER_SPLIT / UNDECLARED_DEPENDENCY / RESOURCE_MISMATCH / WEAK_ACCEPTANCE / GOAL_NOT_COVERED",
      "gate": "P0".."P5",
      "severity": "critical" | "high" | "medium" | "low",
      "stage": "涉及的 stage_id，可空",
      "description": "问题描述",
      "evidence": "计划中的具体证据",
      "suggested_action": "可空"
    }
  ],
  "recommendation": "proceed" | "revise"
}"""

SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
VALID_GATES = ("P0", "P1", "P2", "P3", "P4", "P5")
VALID_SEVERITIES = tuple(SEVERITY_RANK)


class PlanReviewError(RuntimeError):
    """LLM 调用失败或返回非法输出——明确报错，不静默。"""


def _strip_fences(text):
    text = text.strip()
    if text.startswith("```"):
        first_nl = text.find("\n")
        text = text[first_nl + 1:] if first_nl != -1 else text[3:]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def parse_review_json(text):
    """剥 ``` 围栏并解析评审 JSON；非法即抛 PlanReviewError。"""
    try:
        data = json.loads(_strip_fences(text))
    except json.JSONDecodeError as exc:
        raise PlanReviewError(f"评审输出不是合法 JSON: {exc}; 原文片段: {text[:300]}") from exc
    if not isinstance(data, dict) or "verdict" not in data or "findings" not in data:
        raise PlanReviewError("评审输出缺少 verdict/findings 字段")
    if data["verdict"] not in ("pass", "warning", "reject"):
        raise PlanReviewError(f"非法 verdict: {data['verdict']!r}")
    if not isinstance(data["findings"], list):
        raise PlanReviewError("findings 必须是数组")
    for f in data["findings"]:
        if f.get("gate") not in VALID_GATES:
            raise PlanReviewError(f"finding gate 非法: {f.get('gate')!r}")
        if f.get("severity") not in VALID_SEVERITIES:
            raise PlanReviewError(f"finding severity 非法: {f.get('severity')!r}")
    return data


def build_prompt(plan, objective, registry_summary):
    return (
        REVIEW_RUBRIC_V1
        + "\n\n【用户目标 objective】\n" + (objective or "(未提供，请从计划 JSON 中推断)")
        + "\n\n【计划 JSON】\n" + json.dumps(plan, ensure_ascii=False, indent=2)
        + "\n\n【资源注册表摘要】\n" + registry_summary
    )


def summarize_registry(registry):
    lines = []
    for host, info in registry.get("hosts", {}).items():
        lines.append(f"host {host}: role={info.get('role', '?')}")
    lines.append("backends: " + ", ".join(registry.get("backends", [])))
    lines.append("valid_pairs: " + ", ".join(
        f"{h}:{b}" for h, b in registry.get("valid_pairs", [])))
    lines.append("repos: " + "; ".join(
        f"{h}: {'|'.join(rs)}" for h, rs in registry.get("repos", {}).items()))
    return "\n".join(lines)


def worst_severity(findings):
    return max((f.get("severity", "low") for f in findings),
               key=lambda s: SEVERITY_RANK.get(s, 0), default=None)


def aggregate(findings):
    """聚合规则：任一 critical → reject；有 high → warning；否则 pass。

    recommendation: reject → revise；warning → revise；pass → proceed。
    """
    worst = worst_severity(findings)
    if worst == "critical":
        verdict = "reject"
        recommendation = "revise"
    elif worst == "high":
        verdict = "warning"
        recommendation = "revise"
    else:
        verdict = "pass"
        recommendation = "proceed"
    return verdict, recommendation


def gate_rows(findings):
    """按被触及的 P-gate 分行，verdict 取该 gate 内最差 severity 映射。

    critical→reject / high→warning / 其余→pass。返回 [(gate, verdict, findings)]。
    """
    by_gate = {}
    for f in findings:
        by_gate.setdefault(f["gate"], []).append(f)
    rows = []
    for gate in sorted(by_gate, key=VALID_GATES.index):
        gate_findings = by_gate[gate]
        worst = worst_severity(gate_findings)
        if worst == "critical":
            verdict = "reject"
        elif worst == "high":
            verdict = "warning"
        else:
            verdict = "pass"
        rows.append((gate, verdict, gate_findings))
    return rows


def review_plan(plan, objective=None, registry_path=None, call_llm=None):
    """主入口：构建 prompt → 调 LLM → 解析 → 聚合，返回输出合同字典。

    call_llm=None 时走 ModelProvider 路由（plan_review purpose），
    并把 provider/resolved_model/request_id/policy_version 随结果带出
    （model_meta），供 write_plan_validations 留痕。注入 call_llm 时
    model_meta 为 None（单测/确定性路径）。
    """
    from ledger.plan_gate import load_registry, DEFAULT_REGISTRY_PATH
    registry = load_registry(registry_path or DEFAULT_REGISTRY_PATH)
    prompt = build_prompt(plan, objective, summarize_registry(registry))
    model_meta = None
    if call_llm is None:
        resp = complete_for_purpose("plan_review", prompt)
        text = resp.text
        model_meta = resp.meta()
    else:
        text = call_llm(prompt)
    parsed = parse_review_json(text)
    verdict, recommendation = aggregate(parsed["findings"])
    return {
        "verdict": verdict,
        "summary": parsed.get("summary", ""),
        "findings": parsed["findings"],
        "recommendation": recommendation,
        "model_meta": model_meta,
    }


def write_plan_validations(conn, plan, review, plan_revision=None):
    """Shadow 模式落库：按 gate 分行写 plan_validations；不阻断、不改状态。"""
    from ledger.plan_layer import DDL_PLANS, DDL_PLAN_VALIDATIONS, plan_hash
    for ddl in (DDL_PLANS, DDL_PLAN_VALIDATIONS):
        conn.execute(ddl)
    plan_id = plan.get("plan_id", "unknown")
    revision = plan_revision if plan_revision is not None else plan.get("revision", 1)
    meta = review.get("model_meta") or {}
    validator_id = meta.get("resolved_model") or meta.get("provider") \
        or "model-provider-default"
    now = datetime.datetime.now().isoformat(timespec="seconds")
    conn.execute(
        "INSERT OR IGNORE INTO plans (plan_id, revision, objective, mode, risk,"
        " status, plan_json, plan_hash, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (plan_id, revision, plan.get("objective", ""), plan.get("mode", "M0"),
         plan.get("risk", "low"), "proposed", json.dumps(plan, ensure_ascii=False),
         plan_hash(plan), now),
    )
    rows = []
    for gate, verdict, findings in gate_rows(review["findings"]):
        validation_id = f"pv-{uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO plan_validations (validation_id, plan_id, plan_revision,"
            " validator_type, validator_id, validator_version, gate, verdict,"
            " input_hash, result_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (validation_id, plan_id, revision, VALIDATOR_TYPE, validator_id,
             VALIDATOR_VERSION, gate, verdict, plan_hash(plan),
             json.dumps({"summary": review["summary"], "findings": findings,
                         "recommendation": review["recommendation"],
                         **({"model": meta} if meta else {})},
                        ensure_ascii=False), now),
        )
        rows.append((validation_id, gate, verdict))
    conn.commit()
    return rows
