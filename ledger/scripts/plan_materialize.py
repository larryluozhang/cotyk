#!/usr/bin/env python3
"""plan_materialize CLI：把 Plan JSON 物化为 tasks + task_dependencies。

用法：
  python3 scripts/plan_materialize.py --plan plan.json [--db PATH] [--dry-run]

退出码：0 成功 / 2 参数错 / 1 编译或入账失败。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ledger.plan_compiler import PlanCompileError, compile_task_contract, materialize

DEFAULT_DB = REPO_ROOT / "data" / "task-ledger.db"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Plan 物化编译器")
    parser.add_argument("--plan", required=True, help="Plan JSON 文件路径")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="ledger 数据库路径")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印编译结果，不入库")
    args = parser.parse_args(argv)

    plan_path = Path(args.plan)
    if not plan_path.is_file():
        print(f"[参数错] plan 文件不存在: {plan_path}", file=sys.stderr)
        return 2

    try:
        plan = json.loads(plan_path.read_text())
    except json.JSONDecodeError as exc:
        print(f"[参数错] plan JSON 解析失败: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        stages = plan.get("stages") or []
        if not stages:
            print("[编译失败] plan 缺少 stages")
            return 1
        print(f"[dry-run] plan_id={plan.get('plan_id')} revision={plan.get('revision')}"
              f" stages={len(stages)}（不入库）")
        for stage in stages:
            try:
                contract = compile_task_contract(plan, stage)
            except PlanCompileError as exc:
                print(f"[编译失败] {exc}")
                return 1
            print(f"  stage[{stage.get('key')}] -> {json.dumps(contract, ensure_ascii=False)}")
        return 0

    try:
        result = materialize(plan, args.db)
    except PlanCompileError as exc:
        print(f"[编译失败] {exc}")
        return 1
    except Exception as exc:
        print(f"[入账失败] {type(exc).__name__}: {exc}")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
