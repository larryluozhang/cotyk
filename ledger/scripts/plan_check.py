#!/usr/bin/env python3
"""CLI: validate a Plan JSON against the deterministic plan gate."""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ledger.plan_gate import DEFAULT_REGISTRY_PATH, evaluate_plan


def main():
    parser = argparse.ArgumentParser(description="Deterministic plan gate checker")
    parser.add_argument("--plan", required=True, help="path to Plan JSON")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY_PATH,
                        help="path to resource registry JSON")
    parser.add_argument("--json", action="store_true", help="output full JSON verdict")
    args = parser.parse_args()

    try:
        with open(args.plan, "r", encoding="utf-8") as f:
            plan = json.load(f)
    except (OSError, ValueError) as exc:
        print("ERROR: cannot read plan %s: %s" % (args.plan, exc), file=sys.stderr)
        return 1

    verdict = evaluate_plan(plan, registry_path=args.registry)
    if args.json:
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
    else:
        print("overall: %s" % verdict["overall"])
        for gate in verdict["gates"]:
            print("%s: %s" % (gate["gate"], gate["status"]))
            for check in gate["checks"]:
                print("  [%s] %s: %s" % (check["status"], check["id"], check["detail"]))

    return 0 if verdict["overall"] in ("pass", "warning") else 1


if __name__ == "__main__":
    sys.exit(main())
