#!/usr/bin/env python3
"""CLOSE-RESIDUAL-MR（2026-12-10）：残留 MR 收单。

背景：一批 MR 停在 merge_conflict / s0_failed，但交付内容早已随别的 MR 进
main（或 head 已是 target 分支祖先）。账本没结单 → 任务永久 blocked /
inbox 永久挂卡。本脚本按逐单核验结论把 MR 置 merged、写审计决策、推进任务。

结论来源（2026-12-10 逐文件核验 origin/main）：
  1609959d / 2c421e97（bf501895 / task-ledger）head 58a630ab
      → 10 个交付文件中 8 个与 origin/main 逐字节相同（含 ledger/dep_gate.py、
        tests/test_dep_gate.py、scripts/dispatch_nl.py、AGENTS.md），其余差异
        全是 origin/main 后续增量（dispatch.py +49、gates.py +256/-32、
        schema.sql、两个新测试）。head 是 main 的严格子集。
  b40b1d1c（13816cac / task-ledger）head 14a951b5 → 同上。
  299c0f7d（950f99e1 / skill-library）head b6185777 → 已是 origin/master 祖先。
  de7aa3c2（2921bbbc / skill-library）head b1560e02 → 已是 origin/master 祖先。
  c9924704（09e2a576 / cotyk-bridge）head 24e9bd9e
      → 已是 146 部署仓 HEAD 祖先；s0_failed 是 `.venv 不存在` 的环境问题，
        同内容的 04391e47 已 merged。
  8557eb5b（cc11327e / cotyk）→ **不收**：head eba19dba 不是 origin/main
        祖先，802 文件的 monorepo 迁移内容一处都没进 main，需返工。

用法：
    python3 scripts/close_residual_mrs.py            # dry-run，只打印将做什么
    python3 scripts/close_residual_mrs.py --apply    # 落库
"""
from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.core import Ledger  # noqa: E402
from ledger.observability import write_event  # noqa: E402

DEFAULT_DB = ROOT / "data" / "task-ledger.db"
DECISION = "mr_closed_content_in_main"

TARGETS = {
    "1609959d": "10 文件中 8 个与 origin/main 逐字节相同；其余差异均为 main 后续增量",
    "2c421e97": "10 文件中 8 个与 origin/main 逐字节相同；其余差异均为 main 后续增量",
    "b40b1d1c": "同上（DEP-GATE 外科修复交付已随 b0a9d27 入 main）",
    "299c0f7d": "head b6185777 已是 origin/master 祖先（空交付，base==head）",
    "de7aa3c2": "head b1560e02 已是 origin/master 祖先（与已 merged 的 55d37441 同 head）",
    "c9924704": "head 24e9bd9e 已是 146 部署仓 HEAD 祖先；s0_failed 仅因 .venv 缺失",
}
SKIP = {
    "8557eb5b": "head 未入 origin/main，802 文件 monorepo 迁移内容全部未落地，需返工",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _advance_task(L: Ledger, task_id: str, note: str) -> str:
    """把任务推到 merged（走正规 transition_task，尊重状态机）。"""
    for _ in range(3):                       # blocked → awaiting_merge → merged
        st = L.get_task(task_id)["status"]
        if st == "merged":
            return st
        if st not in ("blocked", "awaiting_merge", "reviewing"):
            return st                        # cancelled / failed 等不碰
        to = "awaiting_merge" if st != "awaiting_merge" else "merged"
        L.transition_task(task_id, to, actor_type="system",
                          actor_id="close_residual_mrs",
                          payload={"note": note,
                                   "source": "close_residual_mrs"})
    return L.get_task(task_id)["status"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--apply", action="store_true", help="真正落库（缺省 dry-run）")
    args = ap.parse_args(argv)
    if not Path(args.db).exists():
        print(f"[失败] 库不存在: {args.db}", file=sys.stderr)
        return 1
    L = Ledger(Path(args.db))
    conn = L.conn
    now = _now()
    # 两段式：先在一个事务里把 MR 收单 + 落审计；任务推进单独走
    # transition_task（它自带事务与锁重试，套在外层事务里会自锁死）。
    pending_tasks: list[tuple[str, str]] = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for prefix, reason in TARGETS.items():
            rows = conn.execute(
                "SELECT * FROM merge_requests WHERE merge_request_id LIKE ?",
                (prefix + "%",)).fetchall()
            if len(rows) != 1:
                print(f"[跳过] {prefix}: 匹配 {len(rows)} 条，非唯一")
                continue
            mr = rows[0]
            tid, mr_id = mr["task_id"], mr["merge_request_id"]
            print(f"\n{mr_id[:8]}  task={tid[:8]}  "
                  f"{mr['status']}/{mr['g15_status'] or '-'}  "
                  f"head={mr['head_sha'].split('|')[0][:10]}")
            print(f"  依据: {reason}")
            if mr["status"] == "merged":
                print("  MR 已 merged，幂等跳过")
                continue
            if not args.apply:
                print("  [dry-run] 将置 merged + 落决策 + 任务推进到 merged")
                continue
            ev = {"head_sha_raw": mr["head_sha"],
                  "base_sha_raw": mr["target_base_sha"],
                  "previous_status": mr["status"],
                  "previous_g15_status": mr["g15_status"],
                  "verification": reason,
                  "closed_by": "close_residual_mrs",
                  "closed_at": now}
            conn.execute(
                "UPDATE merge_requests SET status='merged', updated_at=?"
                " WHERE merge_request_id=? AND status<>'merged'", (now, mr_id))
            conn.execute(
                "INSERT INTO merge_decisions (decision_id, merge_request_id,"
                " task_id, decision, tier, policy_version, head_sha, base_sha,"
                " evidence, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (f"md-{prefix}-{DECISION}-{secrets.token_hex(4)}", mr_id, tid,
                 DECISION, mr["risk_tier"] or "unknown",
                 "close-residual-20261210",
                 mr["head_sha"].split("|")[0],
                 mr["target_base_sha"].split("|")[0],
                 json.dumps(ev, ensure_ascii=False), now))
            write_event(conn, event_type="mr_closed_content_in_main",
                        aggregate_type="merge_request", aggregate_id=mr_id,
                        actor_type="system", actor_id="close_residual_mrs",
                        occurred_at=now, payload=ev,
                        idempotency_key=f"close-residual:{mr_id}")
            print("  ✅ MR→merged（决策 + 事件已记）")
            if tid not in [t for t, _ in pending_tasks]:
                pending_tasks.append((tid, mr_id))
        for prefix, why in SKIP.items():
            print(f"\n[不处理] {prefix}: {why}")
        if args.apply:
            conn.execute("COMMIT")
        else:
            conn.execute("ROLLBACK")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if not args.apply:
        print("\n[dry-run] 已回滚，未改动任何数据")
        return 0
    print()
    for tid, mr_id in pending_tasks:
        before = L.get_task(tid)["status"]
        after = _advance_task(L, tid, f"MR {mr_id[:8]} 收单：内容已核验在 main")
        print(f"任务 {tid[:8]} {before}→{after}")
    print("\n已提交")
    return 0


if __name__ == "__main__":
    sys.exit(main())
