#!/usr/bin/env python3
"""plan_submit CLI：把 Plan JSON 提交进审批流（T6a）。

用法：
  python3 scripts/plan_submit.py --plan plan.json [--db PATH]

流程：plan_flow.submit_plan（硬门禁 → shadow reviewer → awaiting_approval/
rejected）。退出码：0 成功（打印 plan_id + 审批卡文本）/ 1 失败。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger.plan_flow import PlanFlowError, submit_plan  # noqa: E402

DEFAULT_DB = REPO_ROOT / "data" / "task-ledger.db"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Plan 审批流提交器")
    parser.add_argument("--plan", required=True, help="Plan JSON 文件路径")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="ledger 数据库路径")
    parser.add_argument("--force-dup", action="store_true",
                        help="显式跳过 H7 开放计划查重（写 plan_dedup_forced 审计）")
    args = parser.parse_args(argv)

    plan_path = Path(args.plan)
    if not plan_path.is_file():
        print(f"[失败] plan 文件不存在: {plan_path}", file=sys.stderr)
        return 1
    try:
        plan = json.loads(plan_path.read_text())
    except json.JSONDecodeError as exc:
        print(f"[失败] plan JSON 解析失败: {exc}", file=sys.stderr)
        return 1

    try:
        result = submit_plan(plan, actor="cli", db=args.db,
                             force_dup=args.force_dup)
    except (PlanFlowError, Exception) as exc:
        print(f"[失败] 提交失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"plan_id={result['plan_id']} revision={result['revision']} "
          f"status={result['status']} gate={result['gate_overall']} "
          f"reviewer={result['reviewer_verdict']}")
    if result.get("status") == "rejected":
        details = [check["detail"] for gate in result.get("gate", {}).get("gates", [])
                   if gate["status"] == "reject" for check in gate["checks"]]
        print("拒绝原因：\n" + "\n".join(details), file=sys.stderr)
    if result.get("card"):
        print(result["card"])
    return 0 if result["status"] == "awaiting_approval" else 1


if __name__ == "__main__":
    raise SystemExit(main())
