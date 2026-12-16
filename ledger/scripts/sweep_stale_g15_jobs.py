#!/usr/bin/env python3
"""G15 二审僵尸 job 清扫：把"过期孤儿" PENDING job 落 REVIEW_TIMEOUT 终态。

背景（僵尸 job 为什么会产生）
----------------------------
g15_jobs 有两道过期防线，但两道都只罩 REVIEWING，罩不住 PENDING：

1. claim_job 的认领条件是 `status='PENDING' AND (deadline_at IS NULL OR
   deadline_at >= now)`——deadline 已过的 PENDING 永远不会被 worker 认领；
2. 硬期限清扫（claim_job 开头）与 sweep_expired_leases 只处理
   status='REVIEWING' 的 job。

于是 `PENDING + deadline_at 已过期` 成为盲区：job 永远等不到认领，也永远
不会被清扫，只能在库里永久僵尸（历史库中 21 条 PENDING 全部如此，其中
绝大多数对应 MR 早已 merged/revoked）。本脚本一次性把这些历史遗留终结掉。

判定规则（保守、可解释）
------------------------
- 只扫 status='PENDING' 且 deadline_at 已过期的 job；REVIEWING /
  ELIGIBILITY_CHECK / 任何终态绝不触碰。
- 对应 MR 的 status ∈ {merged, revoked, cancelled, superseded, expired}
  → 判 orphaned：置终态 REVIEW_TIMEOUT（与硬期限语义一致——保持 blocked，
  不判拒不判批），result_json 记录 note 与 mr_status。
- 对应 MR 仍活动（open/approved/merge_conflict/…）→ 保留不动，仅列出
  （应由 worker 复审）；MR 行缺失/老库无 merge_requests 表 → 同样保留
  交人工，绝不猜测。

安全边界
--------
- 不带 --yes 一律只打印计划（等效 dry-run）；--dry-run 显式给出时
  即使带 --yes 也不写库。
- 写入前在 BEGIN IMMEDIATE 事务内重算"应处理集合"，与计划不一致
  （并发/数据变化）即整体中止回滚，不做部分写入。
- 终态写入复用 ledger.g15_jobs._mark_terminal（写 result_json /
  transitioned_at / updated_at），不做裸 UPDATE。

用法
----
  python3 scripts/sweep_stale_g15_jobs.py                  # 只打印计划（不写库）
  python3 scripts/sweep_stale_g15_jobs.py --yes            # 复核通过后写入
  python3 scripts/sweep_stale_g15_jobs.py --db PATH --yes  # 指定库
  LEDGER_DB=PATH python3 scripts/sweep_stale_g15_jobs.py   # 环境变量指定库

--db 缺省取 LEDGER_DB，再缺省 ~/.task-ledger/ledger.db。
退出码：0 正常（含 0 条要处理）/ 2 用法或库错误 / 3 写入前一致性复核失败。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ledger.g15_jobs import JOB_PENDING, JOB_TIMEOUT, _mark_terminal  # noqa: E402

# MR 已终态 = 孤儿（job 等待的对象已不存在）。其余状态一律视为活动/未知，
# 宁可保留也不误杀——保守优先。
MR_TERMINAL_STATUSES = ("merged", "revoked", "cancelled", "superseded", "expired")

EXIT_OK, EXIT_USAGE, EXIT_RACE = 0, 2, 3

DEFAULT_DB = "~/.task-ledger/ledger.db"


class _RaceError(RuntimeError):
    """写入前一致性复核失败：计划与写入之间库发生了变化。"""


def _now_iso() -> str:
    """与 ledger/g15_jobs._iso 同格式（UTC ISO8601），deadline_at 字符串比较用。"""
    return datetime.now(timezone.utc).isoformat()


def _resolve_db(cli_db: str | None) -> str:
    return (cli_db or os.environ.get("LEDGER_DB")
            or str(Path(DEFAULT_DB).expanduser()))


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _mr_status(conn: sqlite3.Connection, mr_id: str) -> str | None:
    """对应 MR 的 status；MR 行缺失或老库无表 → None（保守保留）。"""
    try:
        row = conn.execute(
            "SELECT status FROM merge_requests WHERE merge_request_id=?",
            (mr_id,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row["status"] if row is not None else None


def build_plan(conn: sqlite3.Connection) -> tuple[list[dict], list[dict]]:
    """扫描过期 PENDING job → (待处理孤儿, 保留列表)。

    只读，无副作用。保留列表里 MR 仍活动的等 worker 复审，MR 缺失的交人工。
    """
    rows = conn.execute(
        "SELECT g15_job_id, merge_request_id, task_id, status, deadline_at"
        " FROM g15_jobs WHERE status=? AND deadline_at IS NOT NULL"
        " AND deadline_at < ? ORDER BY created_at",
        (JOB_PENDING, _now_iso())).fetchall()
    sweep: list[dict] = []
    keep: list[dict] = []
    for row in rows:
        mr_status = _mr_status(conn, row["merge_request_id"])
        rec = {"g15_job_id": row["g15_job_id"], "task_id": row["task_id"],
               "status": row["status"], "deadline_at": row["deadline_at"],
               "mr_status": mr_status}
        if mr_status in MR_TERMINAL_STATUSES:
            rec["reason"] = (f"orphaned: MR 已终态（{mr_status}），job 从未被"
                             " worker 认领 → REVIEW_TIMEOUT")
            sweep.append(rec)
        elif mr_status is None:
            rec["reason"] = "保留：MR 不存在或无 merge_requests 表，无法判定，交人工"
            keep.append(rec)
        else:
            rec["reason"] = "保留：MR 仍活动，应由 worker 复审"
            keep.append(rec)
    return sweep, keep


def _fmt_table(rows: list[dict]) -> list[str]:
    head = ("g15_job_id", "task", "status", "deadline_at", "mr_status", "判定")
    data = [(r["g15_job_id"][:12], r["task_id"][:8], r["status"],
             (r["deadline_at"] or "")[:26], r["mr_status"] or "-", r["reason"])
            for r in rows]
    widths = [max(len(str(x)) for x in col)
              for col in zip(head, *data)] if data else [len(h) for h in head]
    lines = ["  ".join(h.ljust(w) for h, w in zip(head, widths))]
    for row in data:
        lines.append("  ".join(str(x).ljust(w) for x, w in zip(row, widths)))
    return lines


def apply_plan(conn: sqlite3.Connection, plan: list[dict]) -> int:
    """单事务落库：BEGIN IMMEDIATE → 一致性复核 → _mark_terminal → commit。

    复核发现计划与现场不一致（并发/数据变化）→ 回滚并抛 _RaceError，
    绝不部分写入。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        live, _ = build_plan(conn)
        live_ids = {j["g15_job_id"] for j in live}
        plan_ids = {j["g15_job_id"] for j in plan}
        if live_ids != plan_ids:
            conn.rollback()
            raise _RaceError(
                "一致性复核失败：应处理集合已变化"
                f"（计划 {len(plan_ids)} 条：{sorted(i[:12] for i in plan_ids)}；"
                f" 现场 {len(live_ids)} 条：{sorted(i[:12] for i in live_ids)}），"
                "已整体中止，不做部分写入")
        for job in plan:
            _mark_terminal(conn, job, JOB_TIMEOUT, {
                "note": "orphaned: MR 已终态，job 从未被 worker 认领",
                "mr_status": job["mr_status"],
            })
        conn.commit()
        return len(plan)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="清扫 G15 过期孤儿 PENDING job（置 REVIEW_TIMEOUT）")
    ap.add_argument("--db", default=None,
                    help="库路径（缺省 LEDGER_DB，再缺省 ~/.task-ledger/ledger.db）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印计划，不写库（与 --yes 同给时优先）")
    ap.add_argument("--yes", action="store_true",
                    help="确认写入；不带则只打印计划（等效 dry-run）")
    args = ap.parse_args(argv)
    db_path = _resolve_db(args.db)
    dry_run = args.dry_run or not args.yes

    from ledger import db as _db
    try:
        conn = _db.connect(db_path, component="sweep_stale_g15_jobs")
    except sqlite3.Error as exc:
        print(f"打开库失败：{db_path}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "g15_jobs"):
            print(f"[db] {db_path}\ng15_jobs 表不存在，无需清扫")
            return EXIT_OK
        plan, keep = build_plan(conn)
        print(f"[db] {db_path}（模式：{'dry-run，不写库' if dry_run else '写入'}）")
        print("\n将被处理的过期 PENDING job（对应 MR 已终态 → REVIEW_TIMEOUT）：")
        print("\n".join(_fmt_table(plan)))
        terminal_cnt = sum(1 for j in plan if j["mr_status"] in MR_TERMINAL_STATUSES)
        print(f"将处理 {len(plan)} 条（其中 {terminal_cnt} 条对应 MR 已终态）")
        print("\n保留（未触碰）：")
        print("\n".join(_fmt_table(keep)))
        print(f"保留 {len(keep)} 条（MR 仍活动/未知，未触碰）")

        if dry_run:
            print("\n未写入（dry-run）。确认无误后加 --yes 执行。")
            return EXIT_OK
        if not plan:
            print("\n无可处理 job，库未改动。")
            return EXIT_OK
        n = apply_plan(conn, plan)
        print(f"\n写入前一致性复核通过，单事务已落库：{n} 条 → REVIEW_TIMEOUT")
        return EXIT_OK
    except _RaceError as exc:
        print(f"\n错误：{exc}", file=sys.stderr)
        return EXIT_RACE
    except sqlite3.Error as exc:
        print(f"\n库操作失败（已回滚，未写入）：{exc}", file=sys.stderr)
        return EXIT_USAGE
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
