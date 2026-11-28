#!/usr/bin/env python3
"""RC-06 Shadow 人工复核入口（ADR-RECOVERY-v1 §5 毕业条件：≥10 人工标签）。

对 Shadow Replay 报告中的逐条 incident 打人工标签（可恢复性 + 正确动作），
写入 reports/shadow-review-labels.json（纯影子产物，不写账本）。

用法：
  # 看待复核清单 / 毕业进度
  python3 scripts/recovery_shadow_review.py --report reports/shadow-replay-X.json --status
  # 打标签
  python3 scripts/recovery_shadow_review.py --report reports/shadow-replay-X.json \
      --label ledger-1a2b3c4d5e6f --recoverable yes --action RECOVER_EXISTING_DELIVERY \
      --reviewer cherrot [--note 备注可省]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.recovery_shadow import ACTIONS, GRADUATION_MIN_LABELS  # noqa: E402

LABELS_FILE = ROOT / "reports" / "shadow-review-labels.json"
CST = timezone(timedelta(hours=8))


def load_report(path: str) -> dict:
    return json.loads(Path(path).read_text())


def load_labels() -> dict:
    if LABELS_FILE.exists():
        return json.loads(LABELS_FILE.read_text())
    return {}


def save_labels(labels: dict) -> None:
    LABELS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LABELS_FILE.write_text(json.dumps(labels, ensure_ascii=False, indent=2,
                                      sort_keys=True))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--report", required=True)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--label", metavar="INCIDENT_ID")
    ap.add_argument("--recoverable", choices=("yes", "no", "unknown"))
    ap.add_argument("--action", choices=ACTIONS)
    ap.add_argument("--reviewer", default="owner")
    ap.add_argument("--note", default="")
    args = ap.parse_args()

    report = load_report(args.report)
    items = report.get("review_items", [])
    labels = load_labels()
    labeled_ids = [it["incident_id"] for it in items if labels.get(it["incident_id"])]

    if args.status or not args.label:
        print(f"报告 incidents: {len(items)}；已打标签: {len(labeled_ids)}"
              f"/{GRADUATION_MIN_LABELS}（毕业线）")
        grad = report.get("graduation", {})
        print(f"三场景全过: {grad.get('scenarios_pass')}；"
              f"毕业: {'✅' if grad.get('ready') else '⏳'}")
        for it in items:
            mark = "✅" if labels.get(it["incident_id"]) else "⬜"
            print(f" {mark} {it['incident_id']}  reason={it['reason']} "
                  f"commits={it['delivery_commits']} 提案={it['proposed_action']}")
        if not args.label:
            print("打标签：--label <incident_id> --recoverable yes|no|unknown "
                  "--action <ACTION> --reviewer <name>")
        return 0

    if not args.recoverable:
        print("--recoverable 必填（yes/no/unknown）", file=sys.stderr)
        return 2
    if not any(it["incident_id"] == args.label for it in items):
        print(f"{args.label} 不在报告 review_items 中", file=sys.stderr)
        return 2
    labels[args.label] = {
        "recoverable": args.recoverable,
        "correct_action": args.action,
        "reviewer": args.reviewer,
        "note": args.note,
        "labeled_at": datetime.now(CST).isoformat(),
        "report": args.report,
    }
    save_labels(labels)
    print(f"已保存标签 {args.label}（共 {len(labels)} 条）→ {LABELS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
