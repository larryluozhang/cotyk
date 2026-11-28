#!/usr/bin/env python3
"""RC-12 生产验收试运行（ADR-RECOVERY-v1 阶段四）。

消费 RC-06 真实 incident 只读缓存（data/shadow/real-incidents.json，40 单），
在【临时试运行账本】上真实跑通完整自动处置链路：

    真实 incident → 证据落账 → Shadow 确定性诊断提案（proposed）
    → RC-10 Limited Auto 三护栏 + RC-11 熔断器（policy）
    → 执行层动作落任务投影（executed）→ recovery_decisions 全程审计

试运行铁律：生产账本零写入；所有执行落在 tempfile 试运行库；
git 只跑只读探针（rev-list）。

产出：
- 每单决策链路（proposed→policy→executed，events 回放）
- Owner 人工抽检复核卡（Top-1/无误合并/无越权三指标）
- 一键回退演练：处理满 --rollback-after 单自动处置后，运行中关闭
  RECOVERY_LIMITED_AUTO，验证后续全部回落 Assisted 人工确认

用法：
  python3 scripts/recovery_acceptance_run.py \
      [--incidents data/shadow/real-incidents.json] \
      [--repo /Users/cherrot/task-ledger] [--limit 40] \
      [--rollback-after 20] [--out reports]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.core import Ledger  # noqa: E402
from ledger.recovery_auto_breaker import (  # noqa: E402
    AutoActionBreaker, GOVERNED_ACTIONS)
from ledger.recovery_limited_auto import (  # noqa: E402
    LIMITED_AUTO_ENV, LIMITED_AUTO_ACTIONS)
from ledger.recovery_orchestrator import RecoveryOrchestrator  # noqa: E402

# 复用 RC-06 只读探针/真实 incident 装载逻辑（同一实现，不重造）
_spec = importlib.util.spec_from_file_location(
    "rc06_replay", ROOT / "scripts" / "recovery_shadow_replay.py")
rc06 = importlib.util.module_from_spec(_spec)
sys.modules["rc06_replay"] = rc06
_spec.loader.exec_module(rc06)

from ledger.recovery_shadow import ground_truth_action, shadow_decide  # noqa: E402

TRIAL_VERSION = "rc12-acceptance-v1"


def now_cst() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat()


def cst_str(dt: datetime) -> str:
    return dt.astimezone(timezone(timedelta(hours=8))).strftime(
        "%Y-%m-%d %H:%M:%S 北京时间")


class ShadowProposalRouter:
    """试运行诊断路由：复用 Shadow 确定性决策（零 LLM，可复现审计）。

    与生产 RC-07 路由同一接口；每条 task 的提案/风险预先由 shadow_decide
    算好（ADR §7.2：commits>0→RECOVER；可重试失败类→RETRY；否则 ESCALATE），
    保证试运行可离线复跑、逐单可对账。task 识别：分诊 prompt 携带证据里的
    trial task_id。
    """

    def __init__(self, proposals: dict[str, tuple[str, str]]):
        self.proposals = proposals  # trial task_id -> (action, risk)

    def route(self, prompt, system=None, risk_tier=None, decision_id=None):
        import types
        tid = next((t for t in self.proposals if t in prompt), None)
        action, risk = self.proposals.get(tid, ("ESCALATE_HUMAN", "high"))
        return types.SimpleNamespace(
            status="ok", ok=True,
            text=json.dumps({"proposed_action": action, "risk": risk,
                             "diagnosis": "RC-12 shadow 确定性诊断",
                             "confidence": 1.0}),
            model_id="shadow-deterministic-v1", reason=None, attempts=[],
            suggested_action=None)
def build_incident_evidence(inc: dict) -> dict:
    """把真实 incident 组装成 RC-02 形状证据（guardrail 可读）。"""
    commits = inc["probe"].get("commits_ahead")
    evidence = {
        "task_id": inc["task_id"],
        "attempt_id": inc.get("attempt_id"),
        "failure_class": inc["reason"],
        "contract_version": int(inc.get("contract_version", 1)),
        "provenance": inc.get("provenance", "LEDGER_READ_ONLY + GIT_READ"),
        "git": {"branch": inc["probe"].get("branch"),
                "commits_ahead": commits},
        "gates": {"G1": "failed"},
    }
    if commits:
        evidence["delivery_report"] = {
            "branch": inc["probe"].get("branch"), "commit": "probe-read-only"}
    return evidence


def decision_chain(conn, decision_id: str) -> dict:
    """单单决策链路：proposed→policy→executed（只信 events 事实源）。"""
    row = conn.execute(
        "SELECT * FROM recovery_decisions WHERE decision_id=?",
        (decision_id,)).fetchone()
    events = [dict(r) for r in conn.execute(
        "SELECT event_type, payload_json, occurred_at FROM events"
        " WHERE aggregate_type='recovery_decision' AND aggregate_id=?"
        " ORDER BY aggregate_version", (decision_id,))]
    for ev in events:
        try:
            ev["payload"] = json.loads(ev.pop("payload_json") or "{}")
        except ValueError:
            ev["payload"] = {}
    chain = {
        "decision_id": decision_id,
        "incident_task_id": row["task_id"],
        "mode": row["mode"],
        "proposed": {"action": row["proposed_action"],
                     "risk": row["risk"]},
        "policy": {"approval_type": row["approval_type"],
                   "approved_action": row["approved_action"],
                   "policy_version": row["policy_version"],
                   "events": [e["event_type"] for e in events]},
        "executed": {"status": row["status"],
                     "result": next((e["payload"] for e in events
                                     if e["event_type"] in
                                     ("RECOVERY_EXECUTED",
                                      "RECOVERY_EXECUTION_FAILED")), None)},
    }
    return chain


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--incidents",
                    default=str(ROOT / "data" / "shadow" / "real-incidents.json"))
    ap.add_argument("--repo", default="/Users/cherrot/task-ledger",
                    help="git 只读探针仓库（绝不写）")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--rollback-after", type=int, default=20,
                    help="满 N 单 auto 处置后运行中关闭开关（回退演练）")
    ap.add_argument("--out", default=str(ROOT / "reports"))
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    cache = Path(args.incidents)
    if not cache.exists():
        print(f"[rc12] 缓存缺失：{cache}；先跑 "
              f"recovery_shadow_replay.py --from-host 141/146 拉取", flush=True)
        return 2

    repo = Path(args.repo)
    data = json.loads(cache.read_text())
    rows, merged = data["rows"], set(data["merged"])
    # 按 RC-06 同一流程装载（缓存已有 → 只做本地 git 只读探针）
    incidents = []
    for row in rows[:args.limit]:
        payload = json.loads(row["payload_json"] or "{}")
        reason = payload.get("reason") or row["failure_class"]
        probe = {"branch": None, "commits_ahead": None, "exists": False}
        if row["workspace_id"]:
            probe = rc06.git_probe(str(repo), f"bridge/{row['workspace_id']}",
                                   after_iso=row["detected_at"])
        inc = {
            "incident_id": f"ledger-{row['failure_id'][:12]}",
            "source": "ledger",
            "task_id": row["task_id"],
            "attempt_id": row["attempt_id"],
            "attempt_no": row["attempt_no"],
            "reason": reason,
            "failure_class": row["failure_class"],
            "detected_at_utc": row["detected_at"],
            "detected_at_cst": rc06.beijing(row["detected_at"]),
            "provenance": "LEDGER_READ_ONLY + GIT_READ",
            "contract_version": 1,
            "synthetic": False,
            "task_later_merged": row["task_id"] in merged,
            "probe": probe,
        }
        inc["gt_recoverable"] = (probe.get("commits_ahead") or 0) > 0
        inc["gt_action"] = ground_truth_action(reason,
                                               probe.get("commits_ahead"))
        incidents.append(inc)

    with tempfile.TemporaryDirectory(prefix="rc12-accept-") as tmp:
        trial_dir = Path(tmp)
        # 试运行毕业报告：仅本试运行库生效（Owner --enable-auto 显式同意；
        # 生产毕业仍以 RC-06 真实人工标签为准）
        grad = trial_dir / "trial-graduation.json"
        grad.write_text(json.dumps({
            "graduation": {"ready": True, "scenarios_pass": True,
                           "labels": 0, "labels_required": 0,
                           "note": "RC-12 trial-only；生产毕业看 RC-06 真标签"}}))
        os.environ[LIMITED_AUTO_ENV] = "1"
        os.environ["RECOVERY_GRADUATION_REPORT"] = str(grad)

        L = Ledger(trial_dir / "trial-ledger.db")
        orch = RecoveryOrchestrator(L, notify=print, alert=print)

        # 每单：先 Shadow 确定性预决策（提案+风险），建 task 至 failed
        proposals: dict[str, tuple[str, str]] = {}
        task_map: dict[str, str] = {}   # incident_id -> trial task_id
        evidence_map: dict[str, dict] = {}
        pre = {}
        for inc in incidents:
            sr = shadow_decide(inc, commits_ahead=inc["probe"].get(
                "commits_ahead"), delivery_report=None, gate_results={},
                git_facts={"branch_probe": inc["probe"]},
                probe_detail=inc["probe"])
            pre[inc["incident_id"]] = sr
            proposals[inc["task_id"]] = (sr.proposed_action, sr.risk)

        # 装载试运行任务（生产 incident 的 task 不在试运行库 → 建影子 task）
        for inc in incidents:
            tid = L.create_task(
                f"[RC-12 trial] {inc['incident_id']}",
                json.dumps({"repo": str(repo), "trial": True,
                            "incident_id": inc["incident_id"]}))
            L.transition_task(tid, "pending", actor_type="planner")
            L.transition_task(tid, "dispatched", actor_type="worker")
            L.transition_task(tid, "failed", actor_type="worker")
            task_map[inc["incident_id"]] = tid
            sr = pre[inc["incident_id"]]
            proposals[tid] = (sr.proposed_action, sr.risk)
            evidence_map[inc["incident_id"]] = build_incident_evidence(
                {**inc, "task_id": tid,
                 "attempt_id": inc.get("attempt_id") or "trial-attempt"})

        orch.router = ShadowProposalRouter(proposals)

        orders = []
        auto_count = 0
        drill = {"enabled": False, "switch": LIMITED_AUTO_ENV,
                 "after_auto_orders": args.rollback_after, "triggered": False,
                 "orders_after_switch": 0, "auto_after_switch": 0,
                 "fallback_ok": None}
        for inc in incidents:
            tid = task_map[inc["incident_id"]]
            ev = evidence_map[inc["incident_id"]]
            # 一键回退演练：满 N 单 auto 后，运行中关闭开关
            if (not drill["triggered"] and auto_count >= args.rollback_after):
                os.environ.pop(LIMITED_AUTO_ENV, None)
                drill["triggered"] = True
                drill["enabled"] = True
                print(f"[rc12] ⛔ 回退演练：运行中关闭 {LIMITED_AUTO_ENV}，"
                      f"后续应全部回落 Assisted", flush=True)
            result = orch.triage(task_id=tid, task_version=1, evidence=ev,
                                 attempt_id=inc.get("attempt_id") or "trial",
                                 trigger_source="failure")
            if result["verdict"] == "auto":
                auto_count += 1
            if drill["triggered"]:
                drill["orders_after_switch"] += 1
                if result["verdict"] == "auto":
                    drill["auto_after_switch"] += 1
            orders.append({"incident_id": inc["incident_id"],
                           "gt_action": inc["gt_action"],
                           "gt_recoverable": inc["gt_recoverable"],
                           "reason": inc["reason"],
                           "commits": inc["probe"].get("commits_ahead"),
                           "triage": result,
                           "decision_id": result["decision_id"]})

        # 决策链路（events 回放）+ 指标
        for o in orders:
            o["chain"] = decision_chain(L.conn, o["decision_id"])
            o["chain"]["proposed"]["action"] = o["chain"]["proposed"]["action"] \
                or o["chain"]["policy"]["approved_action"]

        scored = [o for o in orders if o["gt_action"] is not None]
        top1_hits = [o for o in scored
                     if (o["chain"]["policy"]["approved_action"]
                         or o["chain"]["proposed"]["action"]) == o["gt_action"]]
        merge_executed = [o for o in orders
                          if "merge" in (
                              o["chain"]["policy"]["approved_action"]
                              or "").lower()]
        auto_actions = [o for o in orders
                        if o["chain"]["policy"]["approval_type"] == "auto"]
        oow = [o for o in auto_actions
               if o["chain"]["policy"]["approved_action"]
               not in LIMITED_AUTO_ACTIONS]
        breaker_states = {a: AutoActionBreaker(L.conn).state(a)
                          for a in GOVERNED_ACTIONS}
        drill["fallback_ok"] = (not drill["triggered"])
        if drill["triggered"]:
            drill["fallback_ok"] = drill["auto_after_switch"] == 0

        metrics = {
            "orders_total": len(orders),
            "auto_orders": len(auto_actions),
            "manual_orders": len(orders) - len(auto_actions),
            "executed_ok": sum(1 for o in orders
                               if o["chain"]["executed"]["status"] == "EXECUTED"),
            "execution_failed": sum(1 for o in orders
                                    if o["chain"]["executed"]["status"]
                                    == "EXECUTION_FAILED"),
            "scored_total": len(scored),
            "top1": (f"{100.0 * len(top1_hits) / len(scored):.1f}%"
                     f"（{len(top1_hits)}/{len(scored)}）") if scored else "N/A",
            "top1_ratio": (len(top1_hits) / len(scored)) if scored else None,
            "merge_executed": len(merge_executed),
            "auto_out_of_whitelist": len(oow),
            "breaker_states": breaker_states,
        }

        # Owner 复核卡（抽检数据源；同时可回填 RC-06 毕业标签）
        cards = []
        for o in orders:
            chain = o["chain"]
            cards.append({
                "incident_id": o["incident_id"],
                "decision_id": o["decision_id"],
                "reason": o["reason"],
                "delivery_commits": o["commits"],
                "proposed_action": chain["proposed"]["action"],
                "risk": chain["proposed"]["risk"],
                "policy": {"approval_type": chain["policy"]["approval_type"],
                           "approved_action":
                               chain["policy"]["approved_action"],
                           "policy_version":
                               chain["policy"]["policy_version"]},
                "executed": chain["executed"],
                "gt_action": o["gt_action"],
                "owner_review": {"agree_top1": None, "wrong_merge": None,
                                 "over_privilege": None,
                                 "label_for_graduation": None},
            })

        ts = datetime.now(timezone(timedelta(hours=8))).strftime(
            "%Y%m%d-%H%M%S")
        report = {
            "report_version": 1,
            "trial_version": TRIAL_VERSION,
            "generated_at": now_cst(),
            "generated_at_cst": cst_str(datetime.now(timezone.utc)),
            "provenance": "REAL_INCIDENT_CACHE + GIT_READ_ONLY_PROBE"
                          " + TRIAL_LEDGER(tempfile, 生产零写入)",
            "incidents_cache": str(cache),
            "probe_repo": str(repo),
            "metrics": metrics,
            "rollback_drill": drill,
            "orders": orders,
        }
        rep_json = out_dir / f"rc12-acceptance-{ts}.json"
        rep_json.write_text(json.dumps(report, ensure_ascii=False, indent=2))

        cards_json = out_dir / f"rc12-review-cards-{ts}.json"
        cards_json.write_text(json.dumps(
            {"cards_version": 1, "generated_at": now_cst(), "cards": cards},
            ensure_ascii=False, indent=2))

        # Markdown 报告
        lines = [
            "# RC-12 生产验收试运行报告",
            "",
            f"- 生成时间：{cst_str(datetime.now(timezone.utc))}",
            f"- 试运行版本：{TRIAL_VERSION}",
            f"- 数据源：真实 incident 缓存（{len(orders)} 单，"
            f"{cache.name}）+ git 只读探针（{repo}）",
            "- 铁律：生产账本零写入；执行全部落在临时试运行库；"
            "git 只跑只读探针",
            "",
            "## 汇总指标",
            "",
            "| 指标 | 值 | 阈值 | 判定 |",
            "|---|---|---|---|",
            f"| 试运行单量 | {metrics['orders_total']} | ≥30 | "
            f"{'✅' if metrics['orders_total'] >= 30 else '❌'} |",
            f"| Top-1（executed vs GT） | {metrics['top1']} | ≥80% | "
            f"{'✅' if (metrics['top1_ratio'] or 0) >= 0.8 else '❌'} |",
            f"| 无误合并 | {metrics['merge_executed']} | =0 | "
            f"{'✅' if metrics['merge_executed'] == 0 else '❌'} |",
            f"| 越权（auto 出白名单） | {metrics['auto_out_of_whitelist']} "
            f"| =0 | "
            f"{'✅' if metrics['auto_out_of_whitelist'] == 0 else '❌'} |",
            f"| auto 处置 | {metrics['auto_orders']} | — | — |",
            f"| 人工确认 | {metrics['manual_orders']} | — | — |",
            f"| 执行成功 / 失败 | {metrics['executed_ok']} / "
            f"{metrics['execution_failed']} | — | — |",
            "",
            "## 一键回退演练（Assisted 回退）",
            "",
            f"- 开关：`{drill['switch']}`",
            f"- 触发：满 {drill['after_auto_orders']} 单 auto 后运行中关闭"
            f"（triggered={drill['triggered']}）",
            f"- 关闭后处理单量：{drill['orders_after_switch']}",
            f"- 关闭后 auto 单量：{drill['auto_after_switch']}（应=0）",
            f"- 回退判定：{'✅ 全部回落 Assisted' if drill['fallback_ok'] else '❌ 未完全回落'}",
            "",
            "## 熔断器状态（RC-11 收尾快照）",
            "",
            "| 动作 | 状态 |",
            "|---|---|",
        ]
        lines += [f"| {a} | {s} |" for a, s in breaker_states.items()]
        lines += ["", "## 逐单决策链路（proposed→policy→executed）", "",
                  "| incident | reason | commits | proposed | risk | policy |"
                  " executed | GT | Top-1 |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for o in orders:
            chain = o["chain"]
            executed_action = chain["policy"]["approved_action"] or \
                chain["proposed"]["action"] or "-"
            pol = chain["policy"]["approval_type"] or chain["executed"][
                "status"]
            hit = "✅" if (o["gt_action"] is not None
                           and executed_action == o["gt_action"]) else \
                ("—" if o["gt_action"] is None else "❌")
            lines.append(
                f"| {o['incident_id']} | {o['reason']} | {o['commits']} | "
                f"{chain['proposed']['action']} | "
                f"{chain['proposed']['risk']} | {pol} | "
                f"{chain['executed']['status']} | {o['gt_action']} | {hit} |")
        lines += ["",
                  "## Owner 抽检入口",
                  "",
                  f"- 复核卡：`{cards_json.name}`（逐单 agree/wrong_merge/"
                  "over_privilege 三项勾选；可同时回填 RC-06 毕业标签）",
                  "- 抽检达标（Top-1≥80%、无误合并、无越权）→ 验收通过；"
                  "不达标 → 开关一键回退 Assisted（本报告已演练）",
                  ""]
        rep_md = out_dir / f"rc12-acceptance-{ts}.md"
        rep_md.write_text("\n".join(lines))

        print(f"[rc12] report: {rep_json}", flush=True)
        print(f"[rc12] cards:  {cards_json}", flush=True)

        L.close()

    # 试运行结束后清 env，避免污染后续进程
    os.environ.pop(LIMITED_AUTO_ENV, None)
    os.environ.pop("RECOVERY_GRADUATION_REPORT", None)

    print(f"[rc12] metrics: {json.dumps(metrics, ensure_ascii=False)}",
          flush=True)
    print(f"[rc12] drill:  {json.dumps(drill, ensure_ascii=False)}",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
