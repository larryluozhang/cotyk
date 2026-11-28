#!/usr/bin/env python3
"""CLI: LLM 异源计划评审（shadow 模式）。

python3 scripts/plan_review.py --plan plan.json [--objective TEXT] \
    [--db PATH] [--registry PATH] [--json] [--enforce]

--db 给了才写 plan_validations；--enforce 仅占位，不改变 shadow 行为。
退出码：0=pass/warning，1=reject/异常。
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.plan_reviewer import PlanReviewError, review_plan, write_plan_validations


def main(argv=None):
    parser = argparse.ArgumentParser(description="LLM plan review (shadow mode)")
    parser.add_argument("--plan", required=True, help="计划 JSON 文件路径")
    parser.add_argument("--objective", default=None, help="用户目标描述")
    parser.add_argument("--db", default=None, help="SQLite 路径（给了才写 plan_validations）")
    parser.add_argument("--registry", default=None, help="resource_registry.json 路径")
    parser.add_argument("--json", action="store_true", help="输出全量 JSON")
    parser.add_argument("--enforce", action="store_true",
                        help="仅占位：shadow 是唯一行为，本参数不改变任何行为")
    args = parser.parse_args(argv)

    try:
        with open(args.plan, "r", encoding="utf-8") as f:
            plan = json.load(f)
        objective = args.objective or plan.get("objective")
        review = review_plan(plan, objective=objective, registry_path=args.registry)
    except (PlanReviewError, json.JSONDecodeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(review, ensure_ascii=False, indent=2))
    else:
        print(f"verdict: {review['verdict']}  recommendation: {review['recommendation']}")
        print(f"summary: {review['summary']}")
        for f in review["findings"]:
            stage = f" [{f['stage']}]" if f.get("stage") else ""
            action = f" → {f['suggested_action']}" if f.get("suggested_action") else ""
            print(f"  {f['gate']} {f['severity']:8s} {f['code']}{stage}: "
                  f"{f['description']}{action}")

    if args.db:
        import sqlite3
        from ledger import db as _db
        conn = _db.connect(args.db, read_only=True)
        try:
            rows = write_plan_validations(conn, plan, review)
            print(f"plan_validations: wrote {len(rows)} rows -> {args.db}")
        finally:
            conn.close()

    return 0 if review["verdict"] in ("pass", "warning") else 1


if __name__ == "__main__":
    sys.exit(main())
