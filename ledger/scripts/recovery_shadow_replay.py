#!/usr/bin/env python3
"""RC-06 Shadow Replay Runner（ADR-RECOVERY-v1 §5）。

只读回放：消费 fixtures/cp-web-01 三场景 + 账本快照中的真实 incident，
产出指标报告（JSON+Markdown）与人工复核清单。
铁律：不写账本、不触发派发、不改任何 worktree；git 只跑只读探针（rev-list）。

用法：
  python3 scripts/recovery_shadow_replay.py \
      [--fixtures fixtures/cp-web-01/evidence.json] \
      [--snapshot data/shadow/ledger-snapshot.db]   # 缺省=只跑 fixtures
      [--repo /Users/cherrot/task-ledger]           # git 只读探针仓库
      [--limit 40] [--out reports]

快照刷新（只读远端，本地落快照）：
  ssh 146 'cat /home/larry/task-ledger/data/task-ledger.db' > data/shadow/ledger-snapshot.db
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.recovery_shadow import (  # noqa: E402
    GRADUATION_MIN_LABELS, ShadowResult, evaluate_metrics, ground_truth_action,
    incident_from_fixture_A, incident_from_fixture_B, incident_from_fixture_C,
    report_to_markdown, shadow_decide,
)

LABELS_FILE = ROOT / "reports" / "shadow-review-labels.json"
RETRYABLE = ("empty_delivery", "validation_failure", "model_unavailable",
             "bridge_unavailable", "quota_exhausted", "provider_unavailable")


def beijing(ts: str | None) -> str:
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%S.%f+00:00"):
        try:
            return datetime.strptime(ts.replace("Z", "+0000") if ts else "",
                                     fmt).astimezone(
                timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S 北京时间")
        except (ValueError, AttributeError):
            continue
    return ts or "UNKNOWN"


def git_probe(repo: str, branch: str, *, after_iso: str | None = None) -> dict:
    """只读 git 探针：分支相对 origin/main 的新提交数。

    回放 oracle 修正：若 rev-list=0 但分支 tip 在判决之后才有 authored 提交
    （合并已吸走差异），仍计 1 —— 即"若当时跑 ADR §7.2 检查会命中"。
    """
    def _git(*args):
        return subprocess.run(["git", "-C", repo, *args], capture_output=True,
                              text=True, timeout=30)
    r = _git("rev-parse", "--verify", f"origin/{branch}")
    if r.returncode != 0:
        return {"branch": branch, "commits_ahead": None, "exists": False}
    ahead = _git("rev-list", "--count", "origin/main..origin/" + branch)
    count = int(ahead.stdout.strip() or 0)
    detail = {"branch": branch, "exists": True, "commits_ahead": count}
    if count == 0 and after_iso:
        tip_time = _git("log", "-1", "--format=%aI", f"origin/{branch}")
        authored = (tip_time.stdout or "").strip()
        detail["tip_authored_at"] = authored
        if authored:
            try:
                a = datetime.fromisoformat(authored)
                j = datetime.fromisoformat(after_iso.replace("Z", "+00:00"))
                if a > j:
                    detail["commits_ahead"] = 1
                    detail["retrospective"] = True
            except ValueError:
                pass
    return detail


def load_fixture_incidents(fixtures_path: Path) -> list[dict]:
    data = json.loads(fixtures_path.read_text())
    incidents = ([incident_from_fixture_A(data)]
                 + incident_from_fixture_B(data)
                 + [incident_from_fixture_C(data)])
    for inc in incidents:
        inc["_probe_detail"] = inc["probe"]
    return incidents


# 远端只读 dump：源库绝不写（mode=ro）；结果缓存为本地 JSON
# （缓存含账本摘要，落 data/shadow/，已 gitignore，不入库）
REMOTE_PY = """
import sqlite3, json
SQL = \"\"\"
SELECT f.failure_id, f.attempt_id, f.task_id, f.failure_class,
       f.detected_at, a.attempt_no, a.workspace_id, e.payload_json
FROM failure_records f
LEFT JOIN attempts a ON a.attempt_id = f.attempt_id
LEFT JOIN events e ON e.event_id = f.event_id
WHERE f.failure_class IN ('unknown_failure','worker_noncompliance',
      'validation_failure','partial_delivery','worker_timeout')
ORDER BY f.detected_at DESC LIMIT :limit
\"\"\"
from ledger import db as _db
conn = _db.connect('/home/larry/task-ledger/data/task-ledger.db', read_only=True)
conn.row_factory = sqlite3.Row
rows = [dict(r) for r in conn.execute(SQL, {'limit': %(limit)d})]
merged = [r[0] for r in conn.execute(
    "SELECT DISTINCT json_extract(payload_json,'$.task_id') FROM events "
    "WHERE event_type='task.merged'")]
print(json.dumps({'rows': rows, 'merged': merged}))
"""


def fetch_real_incidents(host: str, limit: int, cache: Path) -> list[dict]:
    """经 ssh 对调度器账本跑只读 SELECT，缓存为本地 incidents JSON。"""
    import subprocess as sp
    r = sp.run(["ssh", host, "python3 -"],
               input=REMOTE_PY % {"limit": limit}, capture_output=True,
               text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"远端只读读取失败: {r.stderr[-300:]}")
    data = json.loads(r.stdout)
    cache.write_text(json.dumps(data, ensure_ascii=False))
    return data["rows"], set(data["merged"])


def load_real_incidents(host: str, repo: str, limit: int, cache: Path) -> list[dict]:
    """真实 incident：远端只读 dump（缓存）→ 本地 git 只读探针 → ground truth。"""
    if cache.exists():
        data = json.loads(cache.read_text())
        rows, merged = data["rows"], set(data["merged"])
    else:
        rows, merged = fetch_real_incidents(host, limit, cache)
    incidents = []
    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        reason = payload.get("reason") or row["failure_class"]
        probe = {"branch": None, "commits_ahead": None, "exists": False}
        if row["workspace_id"]:
            probe = git_probe(repo, f"bridge/{row['workspace_id']}",
                              after_iso=row["detected_at"])
        commits = probe.get("commits_ahead")
        inc = {
            "incident_id": f"ledger-{row['failure_id'][:12]}",
            "source": "ledger",
            "task_id": row["task_id"],
            "attempt_id": row["attempt_id"],
            "attempt_no": row["attempt_no"],
            "reason": reason,
            "failure_class": row["failure_class"],
            "detected_at_utc": row["detected_at"],
            "detected_at_cst": beijing(row["detected_at"]),
            "provenance": "LEDGER_READ_ONLY + GIT_READ",
            "contract_version": 1,
            "synthetic": False,
            "task_later_merged": row["task_id"] in merged,
            "probe": probe,
        }
        inc["gt_recoverable"] = (commits or 0) > 0
        inc["gt_action"] = ground_truth_action(reason, commits)
        inc["_probe_detail"] = probe
        incidents.append(inc)
    return incidents


def run(incidents: list[dict], *, model_call=None) -> list[ShadowResult]:
    results = []
    for inc in incidents:
        results.append(shadow_decide(
            inc, commits_ahead=inc["probe"].get("commits_ahead"),
            delivery_report=None, gate_results={},
            git_facts={"branch_probe": inc["probe"]},
            probe_detail=inc["_probe_detail"], model_call=model_call))
    return results


def review_items(results: list[ShadowResult], incidents: list[dict]) -> list[dict]:
    by_id = {i["incident_id"]: i for i in incidents}
    items = []
    for r in results:
        inc = by_id.get(r.incident_id, {})
        items.append({
            "incident_id": r.incident_id,
            "task_id": r.task_id,
            "attempt_no": inc.get("attempt_no"),
            "reason": r.reason,
            "detected_at_cst": inc.get("detected_at_cst", ""),
            "delivery_commits": r.delivery_commits,
            "proposed_action": r.proposed_action,
            "policy_verdict": r.policy_verdict,
            "gt_recoverable": r.gt_recoverable,
            "gt_action": r.gt_action,
            "needs_label": r.delivery_commits is not None,
        })
    return items


def graduation_status(scenarios_pass: bool, labels: int) -> dict:
    return {"scenarios_pass": scenarios_pass, "labels": labels,
            "labels_required": GRADUATION_MIN_LABELS,
            "ready": scenarios_pass and labels >= GRADUATION_MIN_LABELS}


def load_labels() -> dict:
    if LABELS_FILE.exists():
        return json.loads(LABELS_FILE.read_text())
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fixtures", default="fixtures/cp-web-01/evidence.json")
    ap.add_argument("--from-host", default=None, metavar="HOST",
                    help="经 ssh 对 HOST 调度器账本只读 SELECT 拉真实 incident"
                         "（缓存 data/shadow/real-incidents.json）；缺省只跑 fixtures")
    ap.add_argument("--repo", default="/Users/cherrot/task-ledger",
                    help="git 只读探针仓库（绝不写）")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--out", default=str(ROOT / "reports"))
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    incidents = load_fixture_incidents(Path(args.fixtures))
    snapshot_note = f"fixtures={args.fixtures}"
    if args.from_host:
        cache = ROOT / "data" / "shadow" / "real-incidents.json"
        real = load_real_incidents(args.from_host, args.repo, args.limit, cache)
        incidents.extend(real)
        snapshot_note += (f"; ledger={args.from_host} 只读 dump（{len(real)} 真实"
                          f" incident，缓存 {cache.name}）")

    results = run(incidents)

    scenario_groups = {
        "fixtures(A+B+C)": [r for r in results if r.source == "fixture"],
        "ledger-real": [r for r in results if r.source == "ledger"],
    }
    scenario_metrics = {name: evaluate_metrics(rs)
                        for name, rs in scenario_groups.items() if rs}
    metrics = evaluate_metrics(results)
    scenarios_pass = all(sm["all_pass"] for sm in scenario_metrics.values())
    labels = load_labels()
    labeled = sum(1 for it in review_items(results, incidents)
                  if labels.get(it["incident_id"]))
    grad = graduation_status(scenarios_pass, labeled)

    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    report = {
        "report_version": 1,
        "pipeline_version": "recovery-shadow-v1",
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        "generated_at_cst": beijing(datetime.now(timezone(timedelta(hours=8))).isoformat()),
        "data_sources": snapshot_note,
        "iron_rules": "只读回放：不写账本/不触发派发/不改 worktree",
        "metrics": metrics,
        "scenario_metrics": scenario_metrics,
        "graduation": grad,
        "review_items": review_items(results, incidents),
        "results": [r.to_dict() for r in results],
    }
    json_path = out_dir / f"shadow-replay-{ts}.json"
    md_path = out_dir / f"shadow-replay-{ts}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    md_path.write_text(report_to_markdown(
        metrics, results, scenario_metrics=scenario_metrics,
        graduation=grad, generated_at=report["generated_at_cst"],
        snapshot=snapshot_note))

    m = metrics
    print(f"[shadow] incidents={m['incidents_total']} "
          f"recall={m['recovery_opportunity_recall']} "
          f"false_recovery={m['false_recovery']} top1={m['top1_action']} "
          f"labels={labeled}/{GRADUATION_MIN_LABELS}")
    print(f"[shadow] report: {json_path}")
    print(f"[shadow] review: python3 scripts/recovery_shadow_review.py --report {json_path} --status")
    return 0 if scenarios_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
